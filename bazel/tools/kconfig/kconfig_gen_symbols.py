# SPDX-FileCopyrightText: Copyright 2026 The Pigweed Authors
# SPDX-License-Identifier: Apache-2.0

import os
import shutil
import sys
import argparse
import hashlib
import tempfile
import re
import subprocess
from pathlib import Path
from concurrent.futures import ProcessPoolExecutor
import collections

import kconfig_utils
import discovery_utils

try:
    import yaml

    try:
        from yaml import CSafeLoader as SafeLoader
    except ImportError:
        from yaml import SafeLoader
except ImportError:
    yaml = None


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--zephyr-base", required=True)
    parser.add_argument("--modules", nargs="+", default=[])
    parser.add_argument("--board-dirs", nargs="+", default=[])
    parser.add_argument("--oot-dts-roots", nargs="+", default=[])
    parser.add_argument("--build-files", nargs="+", default=[])
    parser.add_argument("--output", required=True)
    parser.add_argument("--jobs", "-j", type=int, default=None, help="Number of parallel processes to use for parsing")
    return parser.parse_args()


def find_soc_source_directories(zephyr_base, modules=None, *, tracker):
    # Only modules whose module.yml declares a soc_root contribute SoCs (as in CMake).
    for m in modules or []:
        tracker.add(os.path.join(m, "zephyr", "module.yml"))
    soc_roots = [Path(zephyr_base)] + [
        Path(r["soc_root"])
        for r in (discovery_utils.module_hw_roots(m) for m in (modules or []))
        if "soc_root" in r
    ]
    result = []
    for root in soc_roots:
        soc_path = root / "soc"
        if soc_path.is_dir():
            for dirpath, dirs, filenames in kconfig_utils.filtered_walk(soc_path, tracker=tracker):
                if "soc.yml" in filenames:
                    result.append(dirpath)
        else:
            tracker.add(str(soc_path))
    return result


def find_board_source_directories(board_roots, tracker):
    result = []
    for root in board_roots:
        root_path = Path(root)
        if not root_path.exists():
            tracker.add(root)
            continue
        for dirpath, dirs, filenames in kconfig_utils.filtered_walk(root, tracker=tracker):
            if (
                "board.yml" in filenames
                or "Kconfig.board" in filenames
                or "board.Kconfig" in filenames
            ):
                result.append(dirpath)
    return sorted(set(result))


def get_soc_to_clusters(soc_dirs, tracker):
    """Parses soc.yml files to map SoC names to their clusters."""
    soc_to_clusters = {}
    if yaml is None:
        return soc_to_clusters

    for sdir in soc_dirs:
        soc_yml_path = os.path.join(sdir, "soc.yml")
        tracker.add(soc_yml_path)
        if os.path.exists(soc_yml_path):
            try:
                with open(soc_yml_path, "r") as f:
                    content = yaml.load(f, Loader=SafeLoader)

                    def find_socs(node):
                        if isinstance(node, dict):
                            if "socs" in node:
                                for soc in node["socs"]:
                                    sn = soc.get("name")
                                    if sn:
                                        if sn not in soc_to_clusters:
                                            soc_to_clusters[sn] = []
                                        if "cpuclusters" in soc:
                                            for cluster in soc["cpuclusters"]:
                                                cn = cluster.get("name")
                                                if cn and cn not in soc_to_clusters[sn]:
                                                    soc_to_clusters[sn].append(cn)
                            for v in node.values():
                                find_socs(v)
                        elif isinstance(node, list):
                            for item in node:
                                find_socs(item)

                    find_socs(content)
            except Exception as e:
                raise Exception("DEBUG: Failed to parse %s: %s" % (soc_yml_path, e))
    return soc_to_clusters


def discover_board_variants(board_dirs, soc_to_clusters, symbols, tracker):
    """Discovers board and SoC variants from board.yml files using YAML parsing."""
    if yaml is None:
        return

    for bdir in board_dirs:
        for bfile in ["board.yml", "board.yaml"]:
            bpath = os.path.join(bdir, bfile)
            tracker.add(bpath)
            if os.path.exists(bpath):
                try:
                    with open(bpath, "r") as f:
                        content = yaml.load(f, Loader=SafeLoader)

                    if not content:
                        continue

                    # Handle both 'board' (singular) and 'boards' (plural) formats
                    boards = []
                    if isinstance(content.get("board"), dict):
                        boards.append(content["board"])
                    if isinstance(content.get("boards"), list):
                        boards.extend(content["boards"])

                    for board in boards:
                        b_name = board.get("name", "").upper()
                        if not b_name:
                            continue

                        board_revisions = list(dict.fromkeys(
                            discovery_utils.extract_board_revisions(content)
                            + discovery_utils.extract_board_revisions(board)
                        ))
                        rev_dir = os.path.join(bdir, "revisions")
                        if os.path.isdir(rev_dir):
                            tracker.add_dir(rev_dir)
                            for entry in sorted(os.listdir(rev_dir)):
                                for sfx in ("_defconfig", ".conf", ".overlay"):
                                    if entry.endswith(sfx) and entry[: -len(sfx)] not in board_revisions:
                                        board_revisions.append(entry[: -len(sfx)])
                        else:
                            tracker.add(rev_dir)
                        if board_revisions and "CONFIG_BOARD_REVISION" not in symbols:
                            symbols["CONFIG_BOARD_REVISION"] = "string"
                        for rn_raw in board_revisions:
                            rn_upper = kconfig_utils.sanitize_name_for_target(
                                str(rn_raw).upper()
                            )
                            rev_flag_name = f"CONFIG_BOARD_REVISION_{rn_upper}"
                            if rev_flag_name not in symbols:
                                symbols[rev_flag_name] = "bool"
                            board_rev_only = (
                                "CONFIG_BOARD_"
                                + kconfig_utils.sanitize_name_for_target(b_name)
                                + "_"
                                + rn_upper
                            )
                            if board_rev_only not in symbols:
                                symbols[board_rev_only] = "bool"

                        socs = board.get("socs", [])
                        if not isinstance(socs, list):
                            continue

                        for soc in socs:
                            sn_raw = soc.get("name")
                            if not sn_raw:
                                continue

                            sn_upper = sn_raw.upper()
                            base_name = (
                                "CONFIG_BOARD_"
                                + kconfig_utils.sanitize_name_for_target(b_name)
                                + "_"
                                + kconfig_utils.sanitize_name_for_target(sn_upper)
                            )
                            if base_name not in symbols:
                                symbols[base_name] = "bool"

                            # Add board/soc variants from board.yml
                            variants = soc.get("variants", [])
                            if isinstance(variants, list):
                                for var in variants:
                                    vn_raw = var.get("name")
                                    if vn_raw:
                                        vn_upper = vn_raw.upper()
                                        var_name = (
                                            base_name
                                            + "_"
                                            + kconfig_utils.sanitize_name_for_target(
                                                vn_upper
                                            )
                                        )
                                        if var_name not in symbols:
                                            symbols[var_name] = "bool"

                            if "CONFIG_BOARD_REVISION" not in symbols:
                                symbols["CONFIG_BOARD_REVISION"] = "string"

                            for rn_raw in board_revisions:
                                rn_upper = kconfig_utils.sanitize_name_for_target(
                                    str(rn_raw).upper()
                                )
                                board_rev_name = (
                                    "CONFIG_BOARD_"
                                    + kconfig_utils.sanitize_name_for_target(b_name)
                                    + "_"
                                    + rn_upper
                                )
                                if board_rev_name not in symbols:
                                    symbols[board_rev_name] = "bool"

                                soc_rev_name = base_name + "_" + rn_upper
                                if soc_rev_name not in symbols:
                                    symbols[soc_rev_name] = "bool"

                                if sn_raw in soc_to_clusters:
                                    for cn in soc_to_clusters[sn_raw]:
                                        full_name = (
                                            base_name
                                            + "_"
                                            + kconfig_utils.sanitize_name_for_target(cn.upper())
                                            + "_"
                                            + rn_upper
                                        )
                                        if full_name not in symbols:
                                            symbols[full_name] = "bool"

                            # Add cluster variants
                            if sn_raw in soc_to_clusters:
                                for cn in soc_to_clusters[sn_raw]:
                                    full_name = (
                                        base_name
                                        + "_"
                                        + kconfig_utils.sanitize_name_for_target(
                                            cn.upper()
                                        )
                                    )
                                    if full_name not in symbols:
                                        symbols[full_name] = "bool"
                except Exception as e:
                    raise Exception("DEBUG: Failed to parse %s: %s" % (bpath, e))
                break


def setup_kconfig_environment(zephyr_base, tmp_dir, modules=None):
    """Sets up environment variables required for Kconfig parsing."""
    kconfig_utils.sanitize_host_env()
    os.environ["ZEPHYR_BASE"] = zephyr_base
    os.environ["srctree"] = zephyr_base
    os.environ["KCONFIG_BINARY_DIR"] = tmp_dir
    os.environ["CMAKE_BINARY_DIR"] = tmp_dir
    os.environ["APPLICATION_SOURCE_DIR"] = tmp_dir
    os.environ["ARCH_DIR"] = "arch"
    os.environ["SOC_DIR"] = "soc"
    os.environ["BOARD_DIR"] = "boards"
    os.environ["KCONFIG_BOARD_DIR"] = tmp_dir
    os.environ["HWM_SCHEME"] = "v2"
    os.environ["KCONFIG_FUNCTIONS"] = "kconfigfunctions"
    os.environ["TOOLCHAIN_HAS_PICOLIBC"] = "y"
    os.environ["TOOLCHAIN_HAS_NEWLIB"] = "y"
    os.environ["ZEPHYR_TOOLCHAIN_VARIANT"] = "zephyr"

    kconfig_env_file = os.path.join(tmp_dir, "kconfig_module_dirs.env")
    os.makedirs(tmp_dir, exist_ok=True)
    with open(kconfig_env_file, "w") as f:
        if modules:
            for m in modules:
                if os.path.isdir(m):
                    module_name = (
                        kconfig_utils.module_name_from_dir(m)
                        .replace("-", "_")
                        .upper()
                    )
                    m_abs = os.path.abspath(m)
                    f.write(f"ZEPHYR_{module_name}_MODULE_DIR={m_abs}\n")
                    os.environ[f"ZEPHYR_{module_name}_MODULE_DIR"] = m_abs
    os.environ["KCONFIG_ENV_FILE"] = kconfig_env_file


def generate_kconfig_scaffolding(
    tmp_dir, zephyr_base, soc_dirs, board_dirs, modules, oot_dts_roots=[], tracker=None
):
    """Generates the necessary Kconfig tree scaffolding for super-schema parsing.

    If 'tracker' (a kconfig_utils.InputRecorder) is given, the inputs of the
    generated files are recorded.

    Returns:
        The binding files scanned to generate Kconfig.dts (see
        kconfig_utils.generate_kconfig_dts()).
    """
    os.makedirs(tmp_dir, exist_ok=True)

    # Generate aggregation files
    kconfig_utils.generate_aggregation_file(
        os.path.join(tmp_dir, "soc", "Kconfig.defconfig"), soc_dirs, "SoC defconfigs", tracker=tracker
    )
    kconfig_utils.generate_aggregation_file(
        os.path.join(tmp_dir, "soc", "Kconfig"), soc_dirs, "SoC Kconfigs", tracker=tracker
    )
    kconfig_utils.generate_aggregation_file(
        os.path.join(tmp_dir, "soc", "Kconfig.soc"), soc_dirs, "SoC Kconfigs", tracker=tracker
    )
    kconfig_utils.generate_aggregation_file(
        os.path.join(tmp_dir, "soc", "Kconfig.sysbuild"),
        soc_dirs,
        "SoC sysbuild Kconfigs",
        tracker=tracker,
    )

    kconfig_utils.generate_aggregation_file(
        os.path.join(tmp_dir, "boards", "Kconfig.defconfig"),
        board_dirs,
        "Board defconfigs",
        tracker=tracker,
    )
    kconfig_utils.generate_aggregation_file(
        os.path.join(tmp_dir, "boards", "Kconfig"), board_dirs, "Board Kconfigs", True, tracker=tracker
    )
    kconfig_utils.generate_aggregation_file(
        os.path.join(tmp_dir, "boards", "Kconfig.sysbuild"),
        board_dirs,
        "Board sysbuild Kconfigs",
        tracker=tracker,
    )

    # Mock arch Kconfig (Kconfig.zephyr sources it but we'll loop over archs)
    os.makedirs(os.path.join(tmp_dir, "arch"), exist_ok=True)
    with open(os.path.join(tmp_dir, "arch", "Kconfig"), "w") as f:
        f.write("# Placeholder\n")

    kconfig_modules = os.path.join(tmp_dir, "Kconfig.modules")
    kconfig_utils.generate_kconfig_modules(zephyr_base, modules, kconfig_modules, tracker=tracker)

    shield_dts_roots = []
    for container in discovery_utils.get_shield_container_dirs(
        zephyr_base,
        oot_dts_roots,
        modules,
        include_zephyr_base=True,
        tracker=tracker,
    ):
        discovered_shields, _, _ = discovery_utils.discover_shields_in_dir(
            container, tracker=tracker
        )
        for s_dir in dict.fromkeys(discovered_shields.values()):
            bindings_dir = os.path.join(s_dir, "dts", "bindings")
            if os.path.isdir(bindings_dir):
                shield_dts_roots.append(Path(s_dir))
            elif tracker is not None:
                tracker.add(bindings_dir)

    dts_roots = (
        [Path(zephyr_base)]
        + [Path(m) for m in modules]
        + [Path(r) for r in oot_dts_roots]
        + shield_dts_roots
    )
    kconfig_dts = os.path.join(tmp_dir, "Kconfig.dts")
    binding_files = kconfig_utils.generate_kconfig_dts(
        zephyr_base, kconfig_dts, dts_roots, tracker=tracker
    )
    if not os.path.exists(kconfig_dts):
        Path(kconfig_dts).touch()

    # Mock currently unsupported parts of the Kconfig tree
    for f_name in [
        "Kconfig.defconfig",
        "Kconfig.board",
        "Kconfig.sysbuild.modules",
    ]:
        with open(os.path.join(tmp_dir, f_name), "w") as f:
            f.write("# Dummy\n")

    oot_kconfig_shields, oot_kconfig_defconfigs = (
        discovery_utils.discover_oot_shield_kconfigs(
            zephyr_base, oot_dts_roots, modules, tracker=tracker
        )
    )
    with open(os.path.join(tmp_dir, "Kconfig.shield"), "w") as f:
        if oot_kconfig_shields:
            for ks in oot_kconfig_shields:
                f.write(f'osource "{ks}"\n')
        else:
            f.write("# Empty shield Kconfig\n")
    with open(os.path.join(tmp_dir, "Kconfig.shield.defconfig"), "w") as f:
        if oot_kconfig_defconfigs:
            for kd in oot_kconfig_defconfigs:
                f.write(f'osource "{kd}"\n')
        else:
            f.write("# Empty shield defconfig\n")

    return binding_files


_SHARED_SCAFFOLDING_FILES = (
    os.path.join("soc", "Kconfig.defconfig"),
    os.path.join("soc", "Kconfig"),
    os.path.join("soc", "Kconfig.soc"),
    os.path.join("soc", "Kconfig.sysbuild"),
    os.path.join("boards", "Kconfig.defconfig"),
    os.path.join("boards", "Kconfig"),
    os.path.join("boards", "Kconfig.sysbuild"),
    "Kconfig.modules",
    "Kconfig.dts",
    "Kconfig.defconfig",
    "Kconfig.board",
    "Kconfig.sysbuild.modules",
    "Kconfig.shield",
    "Kconfig.shield.defconfig",
)


def _link_kconfig_scaffolding(src_dir, dst_dir):
    """Hardlinks (or copies) pre-generated Kconfig scaffolding into dst_dir."""
    for sub in ("soc", "boards", "arch"):
        os.makedirs(os.path.join(dst_dir, sub), exist_ok=True)
    for rel in _SHARED_SCAFFOLDING_FILES:
        src = os.path.join(src_dir, rel)
        dst = os.path.join(dst_dir, rel)
        if not os.path.exists(src):
            continue
        if os.path.exists(dst):
            os.unlink(dst)
        try:
            os.link(src, dst)
        except OSError:
            shutil.copyfile(src, dst)


def parse_arch_symbols(
    arch, zephyr_base, global_tmp_dir, modules, soc_dirs, board_dirs, oot_dts_roots
):
    """Parses Kconfig for a single architecture in a separate process.

    Returns (arch, symbols, warnings, parsed Kconfig files, inputs), where
    'inputs' is a kconfig_utils.InputRecorder snapshot of everything this parse
    depended on.
    """
    kconfig_dir = os.path.join(zephyr_base, "scripts", "kconfig")
    if kconfig_dir not in sys.path:
        sys.path.insert(0, kconfig_dir)
    import kconfiglib

    arch_tmp_dir = os.path.join(global_tmp_dir, "archs", arch)
    deps = kconfig_utils.InputRecorder()

    # Scaffolding must be arch-specific to avoid conflicts during parallel execution
    setup_kconfig_environment(zephyr_base, arch_tmp_dir, modules)
    if os.path.exists(os.path.join(global_tmp_dir, "Kconfig.modules")):
        _link_kconfig_scaffolding(global_tmp_dir, arch_tmp_dir)
    else:
        generate_kconfig_scaffolding(
            arch_tmp_dir,
            zephyr_base,
            soc_dirs,
            board_dirs,
            modules,
            oot_dts_roots,
            tracker=deps,
        )

    symbols = {}
    warnings_list = []
    parsed_files = set()

    try:
        os.environ["ARCH"] = arch
        os.environ["ARCH_DIR"] = "arch"
        os.environ["SOC_DIR"] = "soc"
        os.environ["BOARD"] = "generic"
        os.environ["BOARD_QUALIFIERS"] = ""
        os.environ["SOC_NAME"] = "none"
        os.environ["BOARD_DIR"] = arch_tmp_dir
        os.environ["KCONFIG_BOARD_DIR"] = arch_tmp_dir

        # Update arch/Kconfig mock to source the real arch Kconfig
        with open(os.path.join(arch_tmp_dir, "arch", "Kconfig"), "w") as f:
            arch_kconfig = os.path.join(zephyr_base, "arch", arch, "Kconfig")
            deps.add(arch_kconfig)
            if os.path.exists(arch_kconfig):
                f.write('source "%s"\n' % arch_kconfig)

        toolchain_arch = (
            "host" if arch == "posix" else "gnuarmemb" if arch == "arm" else "zephyr"
        )
        toolchain_kconfig_dir = os.path.join(
            zephyr_base, "cmake", "toolchain", toolchain_arch
        )
        if not os.path.exists(toolchain_kconfig_dir):
            # Creating it would switch TOOLCHAIN_KCONFIG_DIR.
            deps.add(toolchain_kconfig_dir)
            toolchain_kconfig_dir = os.path.join(
                zephyr_base, "cmake", "toolchain", "zephyr"
            )
        os.environ["TOOLCHAIN_KCONFIG_DIR"] = toolchain_kconfig_dir

        kconf_path = os.path.join(zephyr_base, "Kconfig")
        deps.add(kconf_path)
        with kconfig_utils.record_kconfig_sources(kconfiglib, deps):
            kconf = kconfiglib.Kconfig(kconf_path, warn_to_stderr=False)
        if kconf.warnings:
            for warning in kconf.warnings:
                warnings_list.append(warning)

        for path in set(kconf.kconfig_filenames):
            joined = os.path.join(kconf.srctree, path)
            parsed_files.add(os.path.abspath(joined))
            parsed_files.add(os.path.realpath(joined))

        for name, sym in kconf.syms.items():
            if sym.type == kconfiglib.UNKNOWN:
                continue
            full_name = "CONFIG_" + kconfig_utils.sanitize_name_for_target(name)
            stype = "bool"
            if sym.type in [kconfiglib.INT, kconfiglib.HEX]:
                stype = "int"
            elif sym.type == kconfiglib.STRING:
                stype = "string"

            symbols[full_name] = stype
    except Exception as e:
        print("DEBUG: Exception parsing arch %s: %s" % (arch, e), file=sys.stderr)
        pass

    # kconfiglib, kconfigfunctions and this script's modules, as loaded here.
    deps.add_python_modules(
        os.path.join(zephyr_base, "scripts"), os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    )
    return arch, symbols, warnings_list, parsed_files, deps.snapshot()


def parse_kconfig_authoritative(
    zephyr_base,
    tmp_dir,
    archs,
    modules,
    soc_dirs,
    board_dirs,
    oot_dts_roots,
    symbols,
    warnings_list,
    kconfig_files,
    jobs=None,
    tracker=None,
    binding_files=None,
):
    """Uses kconfiglib to perform an authoritative parse for each architecture in parallel.

    If 'tracker' (a kconfig_utils.InputRecorder) is given, the inputs of every
    per-arch parse are merged into it. If 'binding_files' (a set) is given, the
    binding files scanned to generate Kconfig.dts are added to it.
    """
    scanned_bindings = generate_kconfig_scaffolding(
        tmp_dir,
        zephyr_base,
        soc_dirs,
        board_dirs,
        modules,
        oot_dts_roots,
        tracker=tracker,
    )
    if binding_files is not None:
        binding_files.update(scanned_bindings)

    if jobs == 1:
        results = [
            parse_arch_symbols(
                arch,
                zephyr_base,
                tmp_dir,
                modules,
                soc_dirs,
                board_dirs,
                oot_dts_roots,
            )
            for arch in archs
        ]
    else:
        with ProcessPoolExecutor(max_workers=jobs) as executor:
            futures = [
                executor.submit(
                    parse_arch_symbols,
                    arch,
                    zephyr_base,
                    tmp_dir,
                    modules,
                    soc_dirs,
                    board_dirs,
                    oot_dts_roots,
                )
                for arch in archs
            ]
            results = [future.result() for future in futures]

    for arch, arch_symbols, arch_warnings, arch_kconfig_files, arch_inputs in results:
        warnings_list.extend(arch_warnings)
        kconfig_files.update(arch_kconfig_files)
        if tracker is not None:
            tracker.update(arch_inputs)
        for name, stype in arch_symbols.items():
            if name not in symbols or (stype != "bool" and symbols[name] == "bool"):
                symbols[name] = stype


def _scan_build_or_bzl_content(
    content,
    symbols,
    symbol_settings,
    referenced_symbols=None,
    untyped_symbols=None,
):
    """Extracts Kconfig symbol references and settings from BUILD/.bzl content."""
    for match in re.finditer(
        r"@zephyr_kconfig//:(CONFIG_[A-Za-z0-9_]+)(?:=([^\"\'\s,\]\)]+)|[\"\']\s*:\s*[\"\']([^\"\']*)[\"\'])?",
        content,
    ):
        sym_name = match.group(1)
        eq_val = match.group(2)
        colon_val = match.group(3)
        sym_val = eq_val if eq_val is not None else colon_val
        if referenced_symbols is not None:
            referenced_symbols.add(sym_name)
        if eq_val == "%d":
            symbols[sym_name] = "int"
            if untyped_symbols is not None:
                untyped_symbols.discard(sym_name)
            for rng_match in re.finditer(
                r"for\s+[A-Za-z_][A-Za-z0-9_]*\s+in\s+range\(\s*(\d+)\s*,\s*(\d+)\s*\)",
                content[match.end() : match.end() + 250],
            ):
                for n in range(
                    int(rng_match.group(1)),
                    int(rng_match.group(2)),
                ):
                    symbol_settings[sym_name].add(str(n))
                break
            continue
        if sym_name not in symbols:
            if sym_val and (
                sym_val.isdigit() or sym_val.startswith("0x")
            ):
                symbols[sym_name] = "int"
            elif sym_val is not None and sym_val not in ["true", "false"]:
                symbols[sym_name] = "string"
            else:
                symbols[sym_name] = "bool"
                if sym_val is None and untyped_symbols is not None:
                    untyped_symbols.add(sym_name)
        elif (
            untyped_symbols is not None
            and sym_name in untyped_symbols
            and sym_val
            and (sym_val.isdigit() or sym_val.startswith("0x"))
        ):
            symbols[sym_name] = "int"
            untyped_symbols.discard(sym_name)

        if eq_val:
            symbol_settings[sym_name].add(eq_val)

    if referenced_symbols is not None:
        for match in re.finditer(r"\b(CONFIG_[A-Za-z0-9_]+)\b", content):
            sym_name = match.group(1)
            referenced_symbols.add(sym_name)
            if sym_name not in symbols:
                symbols[sym_name] = "bool"
                if untyped_symbols is not None:
                    untyped_symbols.add(sym_name)


def scan_files_for_dynamic_symbols(
    zephyr_base,
    board_dirs,
    modules,
    symbols,
    symbol_settings,
    kconfig_files,
    tracker,
    referenced_symbols=None,
    extra_build_files=None,
):
    """Scans files for symbols that might not be visible in the static Kconfig tree.

    Every directory walked, missing search dir and file read is recorded in 'tracker'.
    """
    untyped_symbols = set()
    build_files_to_scan = []
    raw_search_dirs = [zephyr_base] + list(board_dirs) + list(modules)
    standalone_build_files = []
    for fpath in extra_build_files or []:
        if os.path.isdir(fpath):
            raw_search_dirs.append(fpath)
        elif os.path.basename(fpath) in ("BUILD", "BUILD.bazel") and os.path.dirname(fpath):
            raw_search_dirs.append(os.path.dirname(fpath))
        else:
            standalone_build_files.append(fpath)

    search_dirs = []
    seen_real_dirs = []
    for d in raw_search_dirs:
        if not os.path.isdir(d):
            tracker.add(d)
            continue
        real_d = os.path.realpath(d)
        if any(
            real_d == seen or real_d.startswith(seen.rstrip(os.sep) + os.sep)
            for seen in seen_real_dirs
        ):
            continue
        seen_real_dirs.append(real_d)
        search_dirs.append(d)

    for d in search_dirs:
        for root, dirs, files in kconfig_utils.filtered_walk(d, tracker=tracker):
            for fname in files:
                if fname == "Kconfig" or fname.startswith("Kconfig."):
                    fpath = os.path.join(root, fname)
                    kconfig_files.add(os.path.abspath(fpath))
                    kconfig_files.add(os.path.realpath(fpath))
                    tracker.add(fpath)
                    try:
                        with open(fpath, "r", errors="ignore") as f:
                            content = f.read()
                            # config/choice
                            for match in re.finditer(
                                r"^\s*(?:menu)?(?:config|choice)\s+([a-zA-Z0-9_.-]+)",
                                content,
                                re.MULTILINE,
                            ):
                                name = match.group(1)
                                if name == "MODULES":
                                    continue
                                full_name = (
                                    "CONFIG_"
                                    + kconfig_utils.sanitize_name_for_target(name)
                                )

                                # Look ahead for type
                                start = match.end()
                                next_match = re.search(
                                    r"^\s*(?:menu)?(?:config|choice)\s+",
                                    content[start:],
                                    re.MULTILINE,
                                    )
                                end = (
                                    start + next_match.start()
                                    if next_match
                                    else len(content)
                                )
                                block = content[start:end]

                                stype = None
                                if re.search(r"^\s*int\b", block, re.MULTILINE):
                                    stype = "int"
                                elif re.search(r"^\s*hex\b", block, re.MULTILINE):
                                    stype = "int"
                                elif re.search(r"^\s*string\b", block, re.MULTILINE):
                                    stype = "string"
                                elif re.search(r"^\s*bool\b", block, re.MULTILINE):
                                    stype = "bool"

                                if stype:
                                    if (
                                        full_name not in symbols
                                        or full_name in untyped_symbols
                                    ):
                                        symbols[full_name] = stype
                                        untyped_symbols.discard(full_name)
                                    elif symbols[full_name] != stype:
                                        symbols[full_name] = "string"
                                else:
                                    if full_name not in symbols:
                                        symbols[full_name] = "string"
                                        untyped_symbols.add(full_name)

                            # Logging Template expansion
                            if "subsys/logging/Kconfig.template.log_config" in content:
                                mod_match = re.search(
                                    r"module\s*=\s*([a-zA-Z0-9_]+)", content
                                )
                                if mod_match:
                                    mod_name = mod_match.group(1)
                                    for suffix in [
                                        "_LOG_LEVEL_OFF",
                                        "_LOG_LEVEL_ERR",
                                        "_LOG_LEVEL_WRN",
                                        "_LOG_LEVEL_INF",
                                        "_LOG_LEVEL_DBG",
                                        "_LOG_LEVEL_DEFAULT",
                                        "_LOG_LEVEL",
                                    ]:
                                        full_name = "CONFIG_" + mod_name + suffix
                                        if (
                                            full_name not in symbols
                                            or full_name in untyped_symbols
                                        ):
                                            symbols[full_name] = (
                                                "bool"
                                                if suffix != "_LOG_LEVEL"
                                                else "int"
                                            )
                                            untyped_symbols.discard(full_name)
                    except:
                        pass
                elif fname in ["BUILD.bazel", "BUILD"] or fname.endswith(".bzl") or fname.endswith(".BUILD"):
                    fpath = os.path.join(root, fname)
                    # Recorded whether or not it references a symbol yet, so that adding the
                    # first CONFIG_ reference re-runs the rule.
                    tracker.add(fpath)
                    build_files_to_scan.append(fpath)
                elif fname.endswith((".yaml", ".yml")) and (
                    os.sep + "dts" + os.sep + "bindings" + os.sep
                ) in (os.sep + root + os.sep):
                    fpath = os.path.join(root, fname)
                    tracker.add(fpath)
                    try:
                        with open(fpath, "r", errors="ignore") as f:
                            content = f.read()
                        # Extract the devicetree binding's `compatible:` string
                        # (e.g. `compatible: "vnd,foo-bar"`) so we can pre-register
                        # the corresponding `CONFIG_DT_HAS_<COMPAT>_ENABLED` bool
                        # flag generated in `Kconfig.dts`.
                        for match in re.finditer(
                            r"^\s*compatible\s*:\s*['\"]?([a-zA-Z0-9_,.\-@/+]+)['\"]?",
                            content,
                            re.MULTILINE,
                        ):
                            # Sanitize non-alphanumeric characters (such as `,` and
                            # `-`) to `_` and uppercase to match Zephyr's DT-to-Kconfig
                            # identifier conversion (e.g. `vnd,foo-bar` -> `VND_FOO_BAR`).
                            compat_ident = re.sub(
                                r"[^a-zA-Z0-9]", "_", match.group(1)
                            ).upper()
                            full_name = f"CONFIG_DT_HAS_{compat_ident}_ENABLED"
                            if (
                                full_name not in symbols
                                or full_name in untyped_symbols
                            ):
                                symbols[full_name] = "bool"
                                untyped_symbols.discard(full_name)
                    except:
                        pass

    for fpath in standalone_build_files:
        tracker.add(fpath)
        build_files_to_scan.append(fpath)

    for fpath in build_files_to_scan:
        try:
            with open(fpath, "r", errors="ignore") as f:
                content = f.read()
        except OSError:
            continue
        if "CONFIG_" in content:
            _scan_build_or_bzl_content(
                content,
                symbols,
                symbol_settings,
                referenced_symbols,
                untyped_symbols,
            )


def write_bazel_build_file(
    output_file, symbols, symbol_settings, referenced_symbols=None
):
    """Writes the discovered symbols into a BUILD.bazel file as Bazel flags."""
    active_symbols = (
        {k: v for k, v in symbols.items() if k in referenced_symbols}
        if referenced_symbols is not None
        else symbols
    )
    sorted_names = sorted(active_symbols.keys())

    with open(output_file, "w") as f:
        f.write(
            'load("@bazel_skylib//rules:common_settings.bzl", "bool_flag", "int_flag", "string_flag")\n'
        )
        f.write('load("@rules_cc//cc:defs.bzl", "cc_library")\n')
        f.write('load("@zephyr//bazel:cc_library.bzl", "zephyr_cc_library")\n\n')
        f.write('package(default_visibility = ["//visibility:public"])\n\n')
        f.write('exports_files(["symbols.txt", "Kconfig.dts"])\n\n')
        f.write("zephyr_cc_library(\n")
        f.write('    name = "kconfig_warnings",\n')
        f.write('    srcs = ["kconfig_warnings.c"],\n')
        f.write(")\n\n")

        for name in sorted_names:
            stype = active_symbols[name]
            if stype == "bool":
                f.write(
                    'bool_flag(name = "%s", build_setting_default = False)\n' % name
                )
                symbol_settings[name].add("true")
                symbol_settings[name].add("false")
            elif stype == "int":
                f.write('int_flag(name = "%s", build_setting_default = 0)\n' % name)
                symbol_settings[name].add("0")
            else:
                f.write('string_flag(name = "%s", build_setting_default = "")\n' % name)

            for val in sorted(symbol_settings[name]):
                f.write(
                    'config_setting(name = "%s=%s", flag_values = {":%s": "%s"})\n'
                    % (name, val, name, val)
                )

    output_dir = os.path.dirname(os.path.abspath(output_file))
    symbols_file = os.path.join(output_dir, "symbols.txt")
    with open(symbols_file, "w") as f:
        if sorted_names:
            f.write("\n".join(sorted_names) + "\n")


def kconfig_inputs_digest(paths, zephyr_base, output_dir, tmp_dir):
    """Returns the SHA-256 over the checkout-independent paths and contents of `paths`.

    Files under `tmp_dir` (generated scaffolding) are skipped. Paths under
    `zephyr_base` are named `zephyr/<relpath>`, others relative to `output_dir`
    (see kconfig_utils.clean_output_path()), since the result is stored in
    --repo_contents_cache.
    """
    abs_tmp_prefix = os.path.abspath(tmp_dir) + os.sep
    real_tmp_prefix = os.path.realpath(tmp_dir) + os.sep
    zephyr_real_prefix = os.path.realpath(zephyr_base) + os.sep
    entries = {}
    for path in paths:
        if (os.path.abspath(path) + os.sep).startswith(abs_tmp_prefix):
            continue
        real = os.path.realpath(path)
        if real in entries or real.startswith(real_tmp_prefix):
            continue
        if real.startswith(zephyr_real_prefix):
            name = "zephyr/" + os.path.relpath(real, zephyr_real_prefix)
        else:
            name = kconfig_utils.clean_output_path(real, output_dir)
        try:
            with open(real, "rb") as fp:
                content_digest = hashlib.file_digest(fp, "sha256").hexdigest()
        except OSError:
            content_digest = "missing"
        entries[real] = f"{name.replace(os.sep, '/')} {content_digest}"
    return hashlib.sha256("\n".join(sorted(entries.values())).encode("utf-8")).hexdigest()


def main():
    args = parse_args()

    zephyr_base = os.path.abspath(args.zephyr_base)
    symbols = {}
    symbol_settings = collections.defaultdict(set)
    referenced_symbols = set()
    kconfig_files = set()
    binding_files = set()
    # Every input of this run, written to deps.txt and dep_dirs.txt.
    deps = kconfig_utils.InputRecorder()

    # 1. Discover all hardware
    soc_dirs = find_soc_source_directories(zephyr_base, tracker=deps, modules=args.modules)
    board_roots = [os.path.join(zephyr_base, "boards")] + args.board_dirs
    board_dirs = find_board_source_directories(board_roots, tracker=deps)

    soc_to_clusters = get_soc_to_clusters(soc_dirs, tracker=deps)
    discover_board_variants(board_dirs, soc_to_clusters, symbols, tracker=deps)

    arch_root = os.path.join(zephyr_base, "arch")
    deps.add_dir(arch_root)
    archs = [
        d for d in sorted(os.listdir(arch_root)) if os.path.isdir(os.path.join(arch_root, d))
    ]

    all_warnings = []
    with tempfile.TemporaryDirectory() as tmp_dir:
        # 2. Setup environment
        setup_kconfig_environment(zephyr_base, tmp_dir, args.modules)

        # 3. Authoritative Parse using kconfiglib (parallelized)
        parse_kconfig_authoritative(
            zephyr_base,
            tmp_dir,
            archs,
            args.modules,
            soc_dirs,
            board_dirs,
            args.oot_dts_roots,
            symbols,
            all_warnings,
            kconfig_files,
            jobs=args.jobs,
            tracker=deps,
            binding_files=binding_files,
        )

        # 4. Fallback: Scan files for dynamic symbols and BUILD/.bzl references
        scan_files_for_dynamic_symbols(
            zephyr_base,
            list(args.board_dirs) + list(args.oot_dts_roots),
            args.modules,
            symbols,
            symbol_settings,
            kconfig_files,
            tracker=deps,
            referenced_symbols=referenced_symbols,
            extra_build_files=args.build_files,
        )

        # 5. Generate BUILD.bazel and symbols.txt
        write_bazel_build_file(
            args.output,
            symbols,
            symbol_settings,
            referenced_symbols=referenced_symbols,
        )

        # Python code that ran in this process; the per-arch parses reported theirs.
        output_dir = os.path.dirname(os.path.abspath(args.output))
        kconfig_dts_src = os.path.join(tmp_dir, "Kconfig.dts")
        kconfig_dts_dst = os.path.join(output_dir, "Kconfig.dts")
        if os.path.exists(kconfig_dts_src):
            shutil.copyfile(kconfig_dts_src, kconfig_dts_dst)
        else:
            Path(kconfig_dts_dst).touch()
        # Digest of the paths and contents of every Kconfig file read and every binding scanned
        # for Kconfig.dts, so that @zc_* (which watches Kconfig.dts) re-runs when a global Kconfig
        # file or a binding is edited, added or removed, even if the generated DT_COMPAT_* symbols
        # stay the same (e.g. a bus variant of an existing compatible, an out-of-tree binding
        # overriding an in-tree compatible, or a shared base binding without `compatible:`).
        kconfig_hash = kconfig_inputs_digest(
            set(kconfig_files) | binding_files, zephyr_base, output_dir, tmp_dir
        )
        with open(kconfig_dts_dst, "a", encoding="utf-8") as f:
            f.write(f"\n# kconfig_inputs_sha256: {kconfig_hash}\n")
        deps.add_python_modules(os.path.join(zephyr_base, "scripts"), os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        deps.add(*kconfig_files)
        deps.write(output_dir=output_dir, exclude_dirs=[tmp_dir])

        # Generate kconfig_warnings.c before tmp_dir is removed so scaffolding paths exist.
        abs_tmp = os.path.abspath(tmp_dir)
        def _clean_warning_path(match):
            path = match.group(0)
            abs_path = os.path.abspath(path)
            if (abs_path + os.sep).startswith(abs_tmp + os.sep):
                return os.path.relpath(abs_path, abs_tmp)
            if os.path.exists(path):
                return kconfig_utils.clean_output_path(path, output_dir)
            return path

        with open(os.path.join(output_dir, "kconfig_warnings.c"), "w") as f:
            f.write("/* AUTO-GENERATED by kconfig_gen_symbols.py, do not edit! */\n\n")
            if all_warnings:
                for warning in all_warnings:
                    rel_warning = re.sub(
                        r"/(?:[^\s:,()]|\([^)]*\))+",
                        _clean_warning_path,
                        warning,
                    )
                    msg = rel_warning.replace('"', '\\"').replace("\n", " ")
                    f.write(f'#warning "Kconfig warning: {msg}"\n')
            else:
                f.write("/* No Kconfig warnings */\n")


if __name__ == "__main__":
    main()
