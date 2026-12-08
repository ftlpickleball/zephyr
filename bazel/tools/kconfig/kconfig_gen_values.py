# SPDX-FileCopyrightText: Copyright 2026 The Pigweed Authors
# SPDX-License-Identifier: Apache-2.0

import os
import sys
import argparse
import contextlib
import inspect
import pickle
import shutil
import subprocess
import tempfile
import types
import json
import re
from pathlib import Path

import kconfig_utils
import discovery_utils

SUPPORTED_ARCHITECTURES = ["arc", "arm", "arm64", "mips", "posix", "riscv", "sparc", "xtensa", "x86", "rx"]

# Add Zephyr's kconfiglib to sys.path
def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--zephyr-base", required=True)
    parser.add_argument("--app-dir", required=True)
    parser.add_argument("--sysbuild-app-dir", default=None)
    parser.add_argument("--board", required=True)
    parser.add_argument("--board-dir", required=True)
    parser.add_argument("--parent-platform", required=True)
    parser.add_argument("--modules", nargs="+", default=[])
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--oot-dts-roots", nargs="+", default=[])
    parser.add_argument("--kconfig-symbols-file", default=None)
    parser.add_argument("--kconfig-dts-file", default=None)
    parser.add_argument("--app-name", default="zephyr_app")
    parser.add_argument("--helper-name", default="")
    parser.add_argument("--toolchain-variant", default=None)
    parser.add_argument("--conf-fragments", nargs="+", default=[])
    parser.add_argument("--forced-conf-fragments", nargs="+", default=[])
    parser.add_argument("--dtc-overlays", nargs="+", default=[])
    parser.add_argument("--shields", nargs="+", default=[])
    return parser.parse_args()


def _list_attr(args, name):
    raw = getattr(args, name, None)
    return list(raw) if isinstance(raw, (list, tuple)) else []


def _extract_shields(args):
    raw = getattr(args, "shields", None)
    if isinstance(raw, str):
        tokens = re.split(r"[;,\s]+", raw.strip())
    elif isinstance(raw, (list, tuple)):
        tokens = []
        for item in raw:
            if isinstance(item, str):
                tokens.extend(re.split(r"[;,\s]+", item.strip()))
    else:
        return []
    result = []
    for tok in tokens:
        if tok and tok not in result:
            result.append(tok)
    return result

def _detect_pre_dt_board_compiler(board_dir, board_qualifiers, tracker=None):
    """Inspects <board_dir>/pre_dt_board.cmake for TOOLCHAIN_VARIANT_COMPILER."""
    if not board_dir:
        return None
    pre_dt_path = os.path.join(board_dir, "pre_dt_board.cmake")
    if tracker is not None:
        tracker.add(pre_dt_path)
    if not os.path.isfile(pre_dt_path):
        return None
    try:
        content = Path(pre_dt_path).read_text(encoding="utf-8")
    except OSError:
        return None

    cmake_quals = "/" + board_qualifiers.lstrip("/") if board_qualifiers else ""

    def _eval_qual_cond(cond_str):
        m_qual = re.search(
            r'(\bNOT\s+)?BOARD_QUALIFIERS\s+MATCHES\s+"([^"]+)"',
            cond_str,
            re.IGNORECASE,
        )
        if not m_qual:
            return True
        matched = bool(re.search(m_qual.group(2), cmake_quals))
        return (not matched) if m_qual.group(1) else matched

    # Each frame is [branch_taken, currently_active]
    qual_stack = []
    detected = None
    for raw_line in content.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        m_if = re.match(r"^if\s*\((.*)\)\s*$", line, re.IGNORECASE)
        if m_if:
            parent_active = all(frame[1] for frame in qual_stack)
            cond_val = parent_active and _eval_qual_cond(m_if.group(1))
            qual_stack.append([cond_val, cond_val])
            continue
        m_elif = re.match(r"^elseif\s*\((.*)\)\s*$", line, re.IGNORECASE)
        if m_elif:
            if qual_stack:
                parent_active = all(frame[1] for frame in qual_stack[:-1])
                taken = qual_stack[-1][0]
                active = parent_active and (not taken) and _eval_qual_cond(m_elif.group(1))
                qual_stack[-1] = [taken or active, active]
            continue
        if re.match(r"^else\s*\(.*\)\s*$", line, re.IGNORECASE):
            if qual_stack:
                parent_active = all(frame[1] for frame in qual_stack[:-1])
                taken = qual_stack[-1][0]
                active = parent_active and (not taken)
                qual_stack[-1] = [True, active]
            continue
        if re.match(r"^endif\s*\(.*\)\s*$", line, re.IGNORECASE):
            if qual_stack:
                qual_stack.pop()
            continue
        if all(frame[1] for frame in qual_stack):
            m_set = re.search(
                r'set\s*\(\s*TOOLCHAIN_VARIANT_COMPILER\s+"?([a-zA-Z0-9_-]+)"?',
                line,
            )
            if m_set:
                detected = m_set.group(1)
    return detected


def _parse_zephyr_version_file(version_path):
    """Parses a Zephyr/MCUboot VERSION file matching cmake/modules/version.cmake."""
    try:
        ver = Path(version_path).read_text(encoding="utf-8")
    except OSError:
        return None
    m_major = re.search(r"(?m)^[ \t]*VERSION_MAJOR[ \t]*=[ \t]*([0-9]+)", ver)
    m_minor = re.search(r"(?m)^[ \t]*VERSION_MINOR[ \t]*=[ \t]*([0-9]+)", ver)
    m_patch = re.search(r"(?m)^[ \t]*PATCHLEVEL[ \t]*=[ \t]*([0-9]+)", ver)
    m_tweak = re.search(r"(?m)^[ \t]*VERSION_TWEAK[ \t]*=[ \t]*([0-9]+)", ver)
    if not (m_major and m_minor and m_patch):
        return None
    major = int(m_major.group(1))
    minor = int(m_minor.group(1))
    patch = int(m_patch.group(1))
    tweak = int(m_tweak.group(1)) if m_tweak else 0
    m_extra = re.search(r"(?m)^[ \t]*EXTRAVERSION[ \t]*=[ \t]*([a-zA-Z0-9.\-]*)", ver)
    extra = m_extra.group(1) if m_extra else ""
    without_tweak = f"{major}.{minor}.{patch}"
    with_tweak = f"{without_tweak}+{tweak}"
    version_string = f"{without_tweak}-{extra}" if extra else without_tweak
    version_tweak_string = with_tweak
    version_extended_string = f"{version_string}+{tweak}"
    version_number_int = (major << 16) | (minor << 8) | patch
    version_int = (version_number_int << 8) | tweak
    return {
        "major": major,
        "minor": minor,
        "patch": patch,
        "tweak": tweak,
        "extra": extra,
        "version_string": version_string,
        "version_tweak_string": version_tweak_string,
        "version_extended_string": version_extended_string,
        "version_number_int": version_number_int,
        "version_number_hex": f"0x{version_number_int:x}",
        "version_hex": f"0x{version_int:x}",
    }


def _find_app_version_file(app_dir, *, tracker=None):
    """Finds VERSION in app_dir (or module root ../../VERSION for boot/zephyr)."""
    if not isinstance(app_dir, (str, os.PathLike)) or not app_dir:
        return None
    abs_app = os.path.abspath(str(app_dir))
    cand_paths = [os.path.join(abs_app, "VERSION")]
    if abs_app.replace("\\", "/").rstrip("/").endswith("/boot/zephyr"):
        cand_paths.append(
            os.path.normpath(os.path.join(abs_app, "..", "..", "VERSION"))
        )
    for p in cand_paths:
        if tracker is not None:
            tracker.add(p)
        if os.path.isfile(p):
            return p
    return None


def _render_version_header(template_content, parsed, version_type="APP"):
    """Renders version.h.in for KERNEL or APP matching cmake/gen_version_h.cmake."""
    build_version_name = (
        "BUILD_VERSION"
        if version_type == "KERNEL"
        else f"{version_type}_BUILD_VERSION"
    )
    template_dict = {
        "VERSION_TYPE": version_type,
        "ZEPHYR_VERSION_CODE": str(parsed["version_number_int"]),
        f"{version_type}VERSION": parsed["version_hex"],
        f"{version_type}_VERSION_NUMBER": parsed["version_number_hex"],
        f"{version_type}_VERSION_MAJOR": str(parsed["major"]),
        f"{version_type}_VERSION_MINOR": str(parsed["minor"]),
        f"{version_type}_PATCHLEVEL": str(parsed["patch"]),
        f"{version_type}_VERSION_TWEAK": str(parsed["tweak"]),
        f"{version_type}_VERSION_EXTRA": parsed["extra"],
        f"{version_type}_VERSION_STRING": parsed["version_string"],
        f"{version_type}_VERSION_EXTENDED_STRING": parsed[
            "version_extended_string"
        ],
        f"{version_type}_VERSION_TWEAK_STRING": parsed["version_tweak_string"],
        f"{version_type}_VERSION_CUSTOMIZATION": "",
        "BUILD_VERSION_NAME": build_version_name,
        build_version_name: "v" + parsed["version_string"],
    }
    if version_type == "KERNEL":
        rendered = template_content.replace("#cmakedefine", "#define")
    else:
        lines = []
        for line in template_content.splitlines():
            if line.startswith("#cmakedefine "):
                macro_tok = (
                    line[len("#cmakedefine ") :]
                    .split(" ", 1)[0]
                    .split("(", 1)[0]
                )
                lines.append(f"/* #undef {macro_tok} */")
            else:
                lines.append(line)
        rendered = "\n".join(lines) + "\n"
    for variable, value in template_dict.items():
        rendered = rendered.replace("@" + variable + "@", value)
    return rendered


def generate_app_version_header(zephyr_base, app_dir, output_dir, *, tracker=None):
    """Generates <output_dir>/zephyr/app_version.h when an app VERSION file exists."""
    ver_file = _find_app_version_file(app_dir, tracker=tracker)
    if not ver_file:
        return None
    parsed = _parse_zephyr_version_file(ver_file)
    if not parsed:
        return None
    template_path = os.path.join(zephyr_base, "version.h.in")
    if tracker is not None:
        tracker.add(template_path)
    if not os.path.isfile(template_path):
        return None
    template_content = Path(template_path).read_text(encoding="utf-8")
    out_path = os.path.join(output_dir, "zephyr", "app_version.h")
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    Path(out_path).write_text(
        _render_version_header(template_content, parsed, "APP"),
        encoding="utf-8",
    )
    return out_path


def setup_environment(args, zephyr_base, output_dir, board_dir, *, tracker=None):
    kconfig_utils.sanitize_host_env()
    os.environ["srctree"] = zephyr_base
    os.environ["ZEPHYR_BASE"] = zephyr_base
    os.environ["KCONFIG_BINARY_DIR"] = output_dir
    app_dir_val = getattr(args, "app_dir", None)
    if isinstance(app_dir_val, (str, os.PathLike)) and app_dir_val:
        os.environ["APPLICATION_SOURCE_DIR"] = os.path.abspath(str(app_dir_val))

    kernel_ver_file = os.path.join(zephyr_base, "VERSION")
    if tracker is not None:
        tracker.add(kernel_ver_file)
    if os.path.isfile(kernel_ver_file):
        kver = _parse_zephyr_version_file(kernel_ver_file)
        if kver:
            os.environ["KERNELVERSION"] = kver["version_hex"]

    app_ver_file = _find_app_version_file(app_dir_val, tracker=tracker)
    if app_ver_file:
        aver = _parse_zephyr_version_file(app_ver_file)
        if aver:
            os.environ["VERSION_MAJOR"] = str(aver["major"])
            os.environ["APP_VERSION_MAJOR"] = str(aver["major"])
            os.environ["APP_VERSION_MINOR"] = str(aver["minor"])
            os.environ["APP_PATCHLEVEL"] = str(aver["patch"])
            os.environ["APP_TWEAK"] = str(aver["tweak"])
            os.environ["APP_VERSION_TWEAK"] = str(aver["tweak"])
            os.environ["APP_VERSION_EXTRA"] = aver["extra"]
            os.environ["APP_VERSION_STRING"] = aver["version_string"]
            os.environ["APP_VERSION_EXTENDED_STRING"] = aver[
                "version_extended_string"
            ]
            os.environ["APP_VERSION_TWEAK_STRING"] = aver[
                "version_tweak_string"
            ]
            os.environ["APPVERSION"] = aver["version_string"]

    # Replicate Zephyr SDK compiler capabilities for Kconfig
    os.environ["TOOLCHAIN_HAS_PICOLIBC"] = "y"
    os.environ["TOOLCHAIN_HAS_NEWLIB"] = "y"

    board_name, board_qualifiers, board_revision = discovery_utils.parse_board_id(args.board)
    if not board_revision:
        board_revision = discovery_utils.get_default_board_revision(
            board_dir, board_name, tracker=tracker
        )
    os.environ["BOARD"] = board_name
    os.environ["BOARD_QUALIFIERS"] = board_qualifiers
    os.environ["BOARD_REVISION"] = board_revision
    shields = _extract_shields(args)
    if shields:
        os.environ["SHIELD_AS_LIST"] = ";".join(shields)
    os.environ["ARCH"] = "*"
    os.environ["HWM_SCHEME"] = "v2"
    os.environ["KCONFIG_FUNCTIONS"] = "kconfigfunctions"

    # Determine toolchain variant and compiler family matching Zephyr CMake
    # (FindHostTools.cmake + cmake/toolchain/zephyr/generic.cmake).
    raw_variant = getattr(args, "toolchain_variant", None)
    if not raw_variant:
        raw_variant = _detect_pre_dt_board_compiler(
            board_dir, board_qualifiers, tracker=tracker
        )

    toolchain_variant = raw_variant
    if toolchain_variant in (None, "", "gcc", "gnu", "llvm", "clang"):
        board_dir_lower = board_dir.lower()
        if "native" in args.board or "boards/native" in board_dir_lower or "posix" in board_dir_lower:
            toolchain_variant = "host"
        else:
            toolchain_variant = "zephyr"

    if raw_variant in ("llvm", "clang"):
        os.environ["TOOLCHAIN_VARIANT_COMPILER"] = "llvm"
        os.environ["TOOLCHAIN_HAS_LIBCXX"] = "y"
    elif raw_variant == "xt-clang":
        os.environ["TOOLCHAIN_HAS_LIBCXX"] = "y"
    elif toolchain_variant in ("zephyr", "host"):
        os.environ["TOOLCHAIN_VARIANT_COMPILER"] = "gnu"
        os.environ["TOOLCHAIN_HAS_GLIBCXX"] = "y"

    os.environ["ZEPHYR_TOOLCHAIN_VARIANT"] = toolchain_variant
    os.environ["TOOLCHAIN_KCONFIG_DIR"] = os.path.join(zephyr_base, "cmake", "toolchain", toolchain_variant)
    os.environ["BOARD_DIR"] = os.path.abspath(board_dir)
    os.environ["KCONFIG_BOARD_DIR"] = os.path.join(output_dir, "boards")
    os.environ["ARCH_DIR"] = "arch"
    os.environ["SOC_DIR"] = "soc"
    os.environ["SOC_NAME"] = "none" # Will be overridden by defconfig

    kconfig_env_file = os.path.join(output_dir, "kconfig_module_dirs.env")
    os.makedirs(output_dir, exist_ok=True)
    with open(kconfig_env_file, "w") as f:
        if args.modules:
            for m in args.modules:
                if os.path.isdir(m):
                    module_name = kconfig_utils.module_name_from_dir(m).replace('-', '_').upper()
                    f.write(f"ZEPHYR_{module_name}_MODULE_DIR={os.path.abspath(m)}\n")
                    os.environ[f"ZEPHYR_{module_name}_MODULE_DIR"] = os.path.abspath(m)
    os.environ["KCONFIG_ENV_FILE"] = kconfig_env_file

def generate_kconfig_aggregations(zephyr_base, args, output_dir, board_dir, *, tracker):
    """Generates the soc/, arch/ and boards/ aggregation Kconfigs and Kconfig.modules."""
    # Generate aggregation Kconfig files
    soc_dirs = []
    # Only modules whose module.yml declares a soc_root contribute SoCs (as in CMake).
    for m in args.modules or []:
        tracker.add(os.path.join(m, "zephyr", "module.yml"))
    soc_roots = [Path(zephyr_base)] + [
        Path(r["soc_root"])
        for r in (discovery_utils.module_hw_roots(m) for m in (args.modules or []))
        if "soc_root" in r
    ]
    for sroot in soc_roots:
        soc_path = sroot / "soc"
        if not soc_path.is_dir():
            tracker.add(str(soc_path))
            continue
        for root, dirs, files in kconfig_utils.filtered_walk(str(soc_path), tracker=tracker):
            if "soc.yml" in files:
                soc_dirs.append(root)
                tracker.add(os.path.join(root, "soc.yml"))

    kconfig_utils.generate_aggregation_file(os.path.join(output_dir, "soc", "Kconfig.defconfig"), soc_dirs, "SoC defconfigs", tracker=tracker)
    kconfig_utils.generate_aggregation_file(os.path.join(output_dir, "soc", "Kconfig"), soc_dirs, "SoC Kconfigs", tracker=tracker)
    kconfig_utils.generate_aggregation_file(os.path.join(output_dir, "soc", "Kconfig.soc"), soc_dirs, "SoC Kconfigs", tracker=tracker)
    kconfig_utils.generate_aggregation_file(os.path.join(output_dir, "soc", "Kconfig.sysbuild"), soc_dirs, "SoC sysbuild Kconfigs", tracker=tracker)

    oot_kconfig_shields, oot_kconfig_defconfigs = (
        discovery_utils.discover_oot_shield_kconfigs(
            zephyr_base,
            _list_attr(args, "oot_dts_roots"),
            _list_attr(args, "modules"),
            tracker=tracker,
        )
    )
    shield_kconfig = os.path.join(output_dir, "Kconfig.shield")
    shield_defconfig = os.path.join(output_dir, "Kconfig.shield.defconfig")
    os.makedirs(os.path.dirname(shield_defconfig), exist_ok=True)
    with open(shield_kconfig, "w", encoding="utf-8") as f:
        if oot_kconfig_shields:
            for ks in oot_kconfig_shields:
                f.write(f'osource "{ks}"\n')
        else:
            f.write("# Empty shield Kconfig\n")
    with open(shield_defconfig, "w", encoding="utf-8") as f:
        if oot_kconfig_defconfigs:
            for kd in oot_kconfig_defconfigs:
                f.write(f'osource "{kd}"\n')
        else:
            f.write("# Empty shield defconfig\n")

    arch_dirs = []
    arch_root = os.path.join(zephyr_base, "arch")
    tracker.add_dir(arch_root)
    for d in sorted(os.listdir(arch_root)):
        if os.path.isdir(os.path.join(arch_root, d)):
            arch_dirs.append(os.path.join(arch_root, d))
    kconfig_utils.generate_aggregation_file(os.path.join(output_dir, "arch", "Kconfig"), arch_dirs, "Arch Kconfigs", tracker=tracker)

    board_dirs = [board_dir]
    kconfig_utils.generate_aggregation_file(os.path.join(output_dir, "boards", "Kconfig.defconfig"), board_dirs, "Board defconfigs", tracker=tracker)
    boards_kconfig_path = os.path.join(output_dir, "boards", "Kconfig")
    kconfig_utils.generate_aggregation_file(boards_kconfig_path, board_dirs, "Board Kconfigs", tracker=tracker)
    board_revision = os.environ.get("BOARD_REVISION", "")
    if board_revision:
        rev_var = re.sub(
            r"[^a-zA-Z0-9_]", "_", f"BOARD_REVISION_{board_revision}"
        ).upper()
        with open(boards_kconfig_path, "a", encoding="utf-8") as f:
            f.write(f"\nconfig {rev_var}\n\tdef_bool y\n")
    kconfig_utils.generate_aggregation_file(os.path.join(output_dir, "boards", "Kconfig.sysbuild"), board_dirs, "Board sysbuild Kconfigs", tracker=tracker)

    board_name = os.environ["BOARD"]
    kconfig_utils.generate_aggregation_file(os.path.join(output_dir, "boards", f"Kconfig.{board_name}"), board_dirs, "Board v2 Kconfigs", tracker=tracker)

    kconfig_modules = os.path.join(output_dir, "Kconfig.modules")
    kconfig_utils.generate_kconfig_modules(zephyr_base, args.modules, kconfig_modules, tracker=tracker)

    kconfig_sysbuild_modules = os.path.join(output_dir, "Kconfig.sysbuild.modules")
    kconfig_utils.generate_kconfig_sysbuild_modules(zephyr_base, args.modules, kconfig_sysbuild_modules, tracker=tracker)


def _is_mcuboot_app_dir(abs_app_dir):
    norm = abs_app_dir.replace("\\", "/").rstrip("/")
    if os.path.basename(norm) == "mcuboot":
        return True
    if norm.endswith("/boot/zephyr"):
        repo_dir = os.path.basename(
            os.path.dirname(os.path.dirname(norm))
        ).lower()
        if "mcuboot" in repo_dir:
            return True
    return False


def _resolve_effective_app_name(app_dir, app_name="", zephyr_base="", helper_name=""):
    clean_name = app_name if isinstance(app_name, str) else ""
    clean_helper = helper_name if isinstance(helper_name, str) else ""
    if not isinstance(app_dir, (str, os.PathLike)) or not app_dir:
        return clean_helper or clean_name
    abs_app_dir = os.path.abspath(str(app_dir)).replace("\\", "/")
    is_in_tree_test_or_sample = False
    if isinstance(zephyr_base, (str, os.PathLike)) and zephyr_base:
        abs_zb = os.path.abspath(str(zephyr_base)).replace("\\", "/").rstrip("/")
        is_in_tree_test_or_sample = abs_app_dir.startswith(
            (abs_zb + "/tests/", abs_zb + "/samples/")
        )
    if not is_in_tree_test_or_sample and (
        clean_name == "mcuboot"
        or clean_helper == "mcuboot"
        or _is_mcuboot_app_dir(abs_app_dir)
    ):
        return "mcuboot"
    return clean_helper or clean_name


def _is_sysbuild_child_domain(app_dir, sysbuild_app_dir, helper_name=""):
    if not isinstance(sysbuild_app_dir, (str, os.PathLike)) or not sysbuild_app_dir:
        return False
    if isinstance(helper_name, str) and bool(helper_name):
        return True
    return os.path.abspath(str(sysbuild_app_dir)) != os.path.abspath(str(app_dir))


def discover_overlays(
    app_dir,
    board_name,
    board_qualifiers,
    board_revision="",
    board_dir="",
    app_name="",
    *,
    tracker,
    sysbuild_app_dir=None,
    zephyr_base="",
    resolved_shields=None,
    helper_name="",
):
    overlays = []
    eff_app_name = _resolve_effective_app_name(
        app_dir, app_name, zephyr_base, helper_name
    )
    is_sb_child = _is_sysbuild_child_domain(app_dir, sysbuild_app_dir, helper_name)
    config_dir = str(app_dir)
    if is_sb_child and eff_app_name:
        sb_img_dir_probe = os.path.join(str(sysbuild_app_dir), "sysbuild", eff_app_name)
        sb_img_prj_probe = os.path.join(sb_img_dir_probe, "prj.conf")
        tracker.add(sb_img_prj_probe)
        if os.path.isfile(sb_img_prj_probe):
            config_dir = sb_img_dir_probe

    # 1. Board-level revision overlays in board_dir
    board_rev_overlays = discovery_utils.get_board_revision_overlays(
        board_dir, board_name, board_qualifiers, board_revision
    )
    tracker.add(*discovery_utils.get_board_revision_overlay_candidates(
        board_dir, board_name, board_qualifiers, board_revision
    ))
    for cand in board_rev_overlays:
        if cand not in overlays:
            overlays.append(cand)

    # 1b. Shield overlays (applied after board/revision DTS, before app overlays)
    if resolved_shields:
        for cand in discovery_utils.get_shield_overlays(
            resolved_shields,
            board_name,
            board_qualifiers,
            board_revision,
            tracker=tracker,
        ):
            if cand not in overlays:
                overlays.append(cand)

    # 2. Board-level app-named overlay in board_dir (e.g., <board_dir>/mcuboot.overlay)
    board_app_overlay_found = False
    if board_dir and eff_app_name:
        board_app_overlay = os.path.join(board_dir, f"{eff_app_name}.overlay")
        tracker.add(board_app_overlay)
        if os.path.exists(board_app_overlay):
            board_app_overlay_found = True
            if board_app_overlay not in overlays:
                overlays.append(board_app_overlay)

    # 3. App-level board overlays in config_dir/boards/ (precedence: base -> qualified -> revision -> qualified revision)
    app_boards_dir = os.path.join(config_dir, "boards")
    app_board_overlays_found = False
    for cand_file in discovery_utils.get_app_board_override_candidates(
        board_name, board_qualifiers, board_revision, "overlay"
    ):
        cand_path = os.path.join(app_boards_dir, cand_file)
        tracker.add(cand_path)
        if os.path.exists(cand_path):
            app_board_overlays_found = True
            if cand_path not in overlays:
                overlays.append(cand_path)

    # 4. Companion / bootloader overlays in parent <sysbuild_app_dir>/sysbuild/
    sysbuild_overlays_found = False
    if is_sb_child and eff_app_name:
        sb_dir = os.path.join(str(sysbuild_app_dir), "sysbuild")
        sb_img_dir = os.path.join(sb_dir, eff_app_name)
        sb_overlay_cands = []
        if os.path.abspath(config_dir) != os.path.abspath(sb_img_dir):
            for cand_file in discovery_utils.get_app_board_override_candidates(
                board_name, board_qualifiers, board_revision, "overlay"
            ):
                sb_overlay_cands.append(os.path.join(sb_img_dir, "boards", cand_file))
        sb_overlay_cands.append(os.path.join(sb_dir, f"{eff_app_name}.overlay"))
        if board_revision:
            sb_overlay_cands.append(
                os.path.join(sb_dir, f"{eff_app_name}_{board_revision}.overlay")
            )
        for cand_path in sb_overlay_cands:
            tracker.add(cand_path)
            if os.path.exists(cand_path):
                sysbuild_overlays_found = True
                if cand_path not in overlays:
                    overlays.append(cand_path)
        if (
            not sysbuild_overlays_found
            and os.path.abspath(config_dir) != os.path.abspath(sb_img_dir)
        ):
            sb_app_overlay = os.path.join(sb_img_dir, "app.overlay")
            tracker.add(sb_app_overlay)
            if os.path.exists(sb_app_overlay):
                sysbuild_overlays_found = True
                if sb_app_overlay not in overlays:
                    overlays.append(sb_app_overlay)

    # 5. Default app overlay (fallback only when no board-specific or sysbuild overlay exists)
    if (
        not board_app_overlay_found
        and not app_board_overlays_found
        and not sysbuild_overlays_found
    ):
        app_overlay = os.path.join(config_dir, "app.overlay")
        tracker.add(app_overlay)
        if os.path.exists(app_overlay) and app_overlay not in overlays:
            overlays.append(app_overlay)

    return overlays

def _make_include_recorder(cmd_preprocessor):
    """Returns a subclass of pcpp's CmdPreprocessor that records, in
    'probed_includes', every path it tries to open for an #include, whether
    or not it exists: creating a missing one would shadow the file used."""

    class IncludeRecorder(cmd_preprocessor):
        def __init__(self, argv):
            # CmdPreprocessor.__init__() runs the whole preprocessing.
            self.probed_includes = []
            super().__init__(argv)

        def on_file_open(self, is_system_include, includepath):
            self.probed_includes.append(includepath)
            return super().on_file_open(is_system_include, includepath)

    return IncludeRecorder

def preprocess_dts(
    args,
    zephyr_base,
    output_dir,
    board_dir,
    *,
    tracker,
    rel_base_dir=None,
    resolved_shields=None,
    shield_dirs=None,
):
    # Determine input DTS file
    board_name = os.environ["BOARD"]
    board_qualifiers = os.environ.get("BOARD_QUALIFIERS", "")
    board_revision = os.environ.get("BOARD_REVISION", "")

    board_base = args.board.split("@")[0]
    candidates = [
        os.path.join(board_dir, f"{board_base.replace('/', '_')}.dts"),
        os.path.join(board_dir, f"{args.board.replace('/', '_')}.dts"),
        os.path.join(board_dir, f"{board_name}.dts"),
    ]

    # In HWM v2, try to find a DTS file matching any SoC in board.yml
    for board_file in ["board.yml", "board.yaml"]:
        board_yml_path = os.path.join(board_dir, board_file)
        tracker.add(board_yml_path)
        if os.path.exists(board_yml_path):
            with open(board_yml_path, 'r') as f:
                content = f.read()
                matches = re.findall(r"-\s*name:\s*(\S+)", content)
                for soc in matches:
                    candidates.append(os.path.join(board_dir, f"{board_name}_{soc}.dts"))
            break

    dts_file = None
    for candidate in candidates:
        tracker.add(candidate)
        if os.path.exists(candidate):
            dts_file = candidate
            break

    if not dts_file:
        raise RuntimeError(f"Could not find DTS file for board {args.board} in {board_dir}. Tried: {candidates}")

    if resolved_shields is None or shield_dirs is None:
        resolved_shields, shield_dirs = discovery_utils.resolve_shields(
            _extract_shields(args),
            zephyr_base,
            _list_attr(args, "oot_dts_roots"),
            _list_attr(args, "modules"),
            tracker=tracker,
        )
    overlays = discover_overlays(
        args.app_dir,
        board_name,
        board_qualifiers,
        board_revision,
        board_dir,
        getattr(args, "app_name", ""),
        tracker=tracker,
        sysbuild_app_dir=getattr(args, "sysbuild_app_dir", None),
        zephyr_base=zephyr_base,
        resolved_shields=resolved_shields,
        helper_name=getattr(args, "helper_name", ""),
    )
    seen_real_overlays = {os.path.realpath(ov) for ov in overlays}
    for extra_overlay in _list_attr(args, "dtc_overlays"):
        tracker.add(extra_overlay)
        real_ov = os.path.realpath(extra_overlay)
        if os.path.exists(extra_overlay) and real_ov not in seen_real_overlays:
            overlays.append(extra_overlay)
            seen_real_overlays.add(real_ov)

    dts_input_path = os.path.join(output_dir, "dts_input.c")
    os.makedirs(output_dir, exist_ok=True)
    with open(dts_input_path, "w") as f:
        f.write("/* Generated by zephyr-bazel - do not edit! */\n")
        f.write(f'#include "{os.path.relpath(dts_file, output_dir)}"\n')
        for overlay in overlays:
            f.write(f'#include "{os.path.relpath(overlay, output_dir)}"\n')

    merged_dts_path = os.path.join(output_dir, "zephyr.dts")

    # Preprocess DTS using pcpp
    from pcpp.pcmd import CmdPreprocessor

    raw_roots = (
        [Path(args.app_dir), Path(board_dir)]
        + [Path(sd) for sd in shield_dirs]
        + [Path(r) for r in _list_attr(args, "oot_dts_roots")]
        + [Path(m) for m in _list_attr(args, "modules")]
        + [Path(zephyr_base)]
    )
    dts_roots = []
    for r in raw_roots:
        if r not in dts_roots:
            dts_roots.append(r)

    pcpp_cmd_args = [
        "pcpp",
        "-D__DTS__=1",
    ]
    if board_revision:
        rev_macro = re.sub(r"[^a-zA-Z0-9_]", "_", board_revision).upper()
        pcpp_cmd_args.append(f"-DBOARD_REVISION_{rev_macro}=1")
    pcpp_cmd_args.extend([
        os.path.abspath(dts_input_path),
        "-o",
        merged_dts_path,
    ])
    for dts_root in dts_roots:
        directories = [
            "include",
            "include/zephyr",
            "dts",
            "dts/common",
        ] + ["dts/" + a for a in SUPPORTED_ARCHITECTURES] + ["dts/vendor"]
        for directory in directories:
            path = dts_root / directory
            if path.exists():
                pcpp_cmd_args.append("-I" + os.path.abspath(path))
            else:
                # Creating it would add an include path, with headers that
                # could shadow the ones found now.
                tracker.add(str(path))

    preprocessor = CmdPreprocessor
    if isinstance(CmdPreprocessor, type):
        preprocessor = _make_include_recorder(CmdPreprocessor)
    cpp = preprocessor(pcpp_cmd_args)
    for item in getattr(cpp, "include_times", []):
        if item.included_abspath and os.path.exists(item.included_abspath):
            tracker.add(item.included_abspath)
    tracker.add(*getattr(cpp, "probed_includes", []))

    if os.path.exists(merged_dts_path):
        abs_out = os.path.abspath(output_dir)
        clean_base_dir = rel_base_dir or output_dir
        def _relativize_line(match):
            prefix, line_path, suffix = match.group(1), match.group(2), match.group(3)
            if os.path.isabs(line_path) or line_path.startswith(".."):
                abs_line = line_path if os.path.isabs(line_path) else os.path.abspath(os.path.join(abs_out, line_path))
                if (abs_line + os.sep).startswith(abs_out + os.sep):
                    rel_line = os.path.relpath(abs_line, abs_out)
                else:
                    rel_line = kconfig_utils.clean_output_path(abs_line, clean_base_dir)
                return f"{prefix}{rel_line}{suffix}"
            return match.group(0)

        with open(merged_dts_path, "r", encoding="utf-8") as f:
            dts_content = f.read()
        new_dts_content = re.sub(r'(?m)^(\s*#\s*(?:line\s+)?\d+\s+")([^"]+)(")', _relativize_line, dts_content)
        if new_dts_content != dts_content:
            with open(merged_dts_path, "w", encoding="utf-8") as f:
                f.write(new_dts_content)

    return merged_dts_path, dts_roots

def _dts_subprocess_env(zephyr_base):
    abs_base = os.path.abspath(zephyr_base)
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in [
            os.path.join(abs_base, "scripts", "dts"),
            os.path.join(abs_base, "scripts", "dts", "python-devicetree", "src"),
            env.get("PYTHONPATH", ""),
        ] if p
    )
    return env


def _is_mock(obj) -> bool:
    return hasattr(obj, "_mock_name") or hasattr(obj, "assert_called")


@contextlib.contextmanager
def _chdir(path):
    prev = os.getcwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(prev)


def _ensure_dts_sys_path(zephyr_base):
    abs_base = os.path.abspath(zephyr_base)
    for d in (
        os.path.join(abs_base, "scripts", "dts", "python-devicetree", "src"),
        os.path.join(abs_base, "scripts", "dts"),
    ):
        if d not in sys.path:
            sys.path.insert(0, d)


def _normalize_edt_obj(edt, output_dir):
    """Normalizes paths inside an in-memory EDT object for reproducible outputs."""
    if getattr(edt, "dts_path", None):
        edt.dts_path = os.path.basename(edt.dts_path)
    if hasattr(edt, "_dt") and getattr(edt._dt, "filename", None):
        edt._dt.filename = os.path.basename(edt._dt.filename)
    if hasattr(edt, "_dt") and getattr(edt._dt, "_base_dir", None):
        edt._dt._base_dir = "."

    abs_out = os.path.abspath(output_dir)
    repo_root_cache = {}
    dir_prefix_cache = {}
    path_cache = {}

    def _is_repo_root_cached(parent: Path) -> bool:
        res = repo_root_cache.get(parent)
        if res is None:
            res = kconfig_utils._is_repo_root(parent)
            repo_root_cache[parent] = res
        return res

    def _clean_dir_prefix(dir_path: str) -> str:
        res = dir_prefix_cache.get(dir_path)
        if res is not None:
            return res
        probe = os.path.join(dir_path, "__probe__")
        rel = os.path.relpath(probe, abs_out)
        if not rel.startswith(".." + os.sep + ".."):
            res = os.path.dirname(rel)
        else:
            res = ""
            for parent in Path(probe).parents:
                if os.path.commonpath([abs_out, str(parent)]) == str(parent):
                    break
                if _is_repo_root_cached(parent):
                    res = os.path.relpath(dir_path, parent)
                    if res == ".":
                        res = ""
                    break
        dir_prefix_cache[dir_path] = res
        return res

    def _clean(path_str: str) -> str:
        res = path_cache.get(path_str)
        if res is not None:
            return res
        abs_path = (
            os.path.abspath(os.path.join(abs_out, path_str))
            if not os.path.isabs(path_str)
            else os.path.abspath(path_str)
        )
        res = path_cache.get(abs_path)
        if res is not None:
            path_cache[path_str] = res
            return res
        dir_path, base = os.path.split(abs_path)
        if not base:
            res = kconfig_utils.clean_output_path(abs_path, abs_out)
        else:
            prefix = _clean_dir_prefix(dir_path)
            res = os.path.join(prefix, base) if prefix else base
        path_cache[path_str] = res
        path_cache[abs_path] = res
        return res

    edt.bindings_dirs = [
        kconfig_utils.clean_output_path(d, abs_out) for d in edt.bindings_dirs
    ]
    edt._binding_paths = [_clean(p) for p in edt._binding_paths]
    for k, v in list(edt._binding_fname2path.items()):
        edt._binding_fname2path[k] = _clean(v)
    seen = set()

    def _clean_binding(b):
        while b is not None and id(b) not in seen:
            seen.add(id(b))
            if b.path:
                b.path = _clean(b.path)
            if getattr(b, "_included_binding_paths", None):
                b._included_binding_paths = {
                    _clean(p) for p in b._included_binding_paths
                }
            b = getattr(b, "child_binding", None)

    for b in edt._compat2binding.values():
        _clean_binding(b)
    for node in edt.nodes:
        _clean_binding(getattr(node, "_binding", None))


def _record_edt_bindings(edt, base_dir, tracker):
    """Records the binding YAML files actually matched by `edt`."""
    seen = set()

    def _visit(b):
        while b is not None and id(b) not in seen:
            seen.add(id(b))
            b_path = getattr(b, "path", None)
            if b_path:
                tracker.add(
                    b_path if os.path.isabs(b_path) else os.path.join(base_dir, b_path)
                )
            for inc in getattr(b, "_included_binding_paths", None) or ():
                tracker.add(inc if os.path.isabs(inc) else os.path.join(base_dir, inc))
            b = getattr(b, "child_binding", None)

    for b in getattr(edt, "_compat2binding", {}).values():
        _visit(b)
    for node in getattr(edt, "nodes", ()):
        _visit(getattr(node, "_binding", None))


def _normalize_edt_pickle(edt_pickle_path, zephyr_base, output_dir):
    if not os.path.exists(edt_pickle_path):
        return
    _ensure_dts_sys_path(zephyr_base)
    with open(edt_pickle_path, "rb") as f:
        edt = pickle.load(f)
    _normalize_edt_obj(edt, output_dir)
    with open(edt_pickle_path, "wb") as f:
        pickle.dump(edt, f, protocol=4)


def generate_edt_pickle(zephyr_base, output_dir, dts_roots, merged_dts_path, *, tracker):
    """Runs edtlib (or gen_edt.py / gen_defines.py) to write edt.pickle."""
    output_edt_pickle_path = os.path.join(output_dir, "edt.pickle")
    output_header = os.path.join(output_dir, "zephyr", "devicetree_generated.h")
    os.makedirs(os.path.dirname(output_header), exist_ok=True)

    zephyr_real_prefix = os.path.realpath(zephyr_base) + os.sep
    bindings_dirs = []
    resolved_bindings_dirs = []
    seen_resolved = set()
    for dts_root in dts_roots:
        for b in ("zephyr/dts/bindings", "dts/bindings"):
            bdir = dts_root / b
            if bdir.exists():
                resolved = bdir.resolve()
                if resolved not in seen_resolved:
                    seen_resolved.add(resolved)
                    resolved_bindings_dirs.append(resolved)
                    bindings_dirs.append(os.path.relpath(bdir, output_dir))
                if not (str(resolved) + os.sep).startswith(zephyr_real_prefix):
                    tracker.add_tree(resolved, kconfig_utils.BINDING_SUFFIXES)
                break
            else:
                tracker.add(str(bdir))

    gen_edt_py = os.path.abspath(os.path.join(zephyr_base, "scripts", "dts", "gen_edt.py"))
    gen_defines_py = os.path.abspath(os.path.join(zephyr_base, "scripts", "dts", "gen_defines.py"))

    tracker.add(gen_edt_py, *kconfig_utils.dts_python_sources(zephyr_base))

    rel_edt_pickle = os.path.relpath(output_edt_pickle_path, output_dir)
    rel_merged_dts = os.path.relpath(merged_dts_path, output_dir)
    rel_dts_debug = os.path.relpath(f"{merged_dts_path}.debug", output_dir)

    if os.path.exists(gen_edt_py):
        vendor_prefix_args = []
        vendor_prefix_files = []
        for bdir in bindings_dirs:
            vp = os.path.join(bdir, "vendor-prefixes.txt")
            vp_abs = os.path.join(output_dir, vp)
            tracker.add(vp_abs)
            if os.path.exists(vp_abs):
                vendor_prefix_args.extend(["--vendor-prefixes", vp])
                vendor_prefix_files.append(vp)

        if not _is_mock(subprocess.run) and os.path.isfile(merged_dts_path):
            _ensure_dts_sys_path(zephyr_base)
            import edtlib_logger
            from devicetree import edtlib

            edtlib_logger.setup_edtlib_logging()
            with _chdir(output_dir):
                vendor_prefixes = {}
                for vp in vendor_prefix_files:
                    vendor_prefixes.update(edtlib.load_vendor_prefixes_txt(vp))
                try:
                    edt = edtlib.EDT(
                        rel_merged_dts,
                        bindings_dirs,
                        workspace_dir=".",
                        warn_reg_unit_address_mismatch=True,
                        default_prop_types=True,
                        infer_binding_for_paths=["/zephyr,user", "/cpus"],
                        werror=False,
                        vendor_prefixes=vendor_prefixes,
                        warn_bus_mismatch=False,
                    )
                except edtlib.EDTError as e:
                    sys.exit(f"devicetree error: {e}")
                with open(rel_dts_debug, "w", encoding="utf-8") as f:
                    print(edt.dts_source, file=f)
            _record_edt_bindings(edt, output_dir, tracker)
            _normalize_edt_obj(edt, output_dir)
            with open(output_edt_pickle_path, "wb") as f:
                pickle.dump(edt, f, protocol=4)
            os.environ["EDT_PICKLE"] = output_edt_pickle_path
            return edt

        # gen_edt.py runs in a subprocess and cannot report which bindings it matched, so every
        # binding file in the bindings directories is an input.
        for resolved in resolved_bindings_dirs:
            tracker.add_tree(resolved, kconfig_utils.BINDING_SUFFIXES)

        gen_edt_args = [
            sys.executable,
            "-B",
            "-s",
            gen_edt_py,
            "--workspace-dir",
            ".",
            "--edt-pickle-out",
            rel_edt_pickle,
            "--dts",
            rel_merged_dts,
            "--bindings-dirs",
        ]
        gen_edt_args.extend(bindings_dirs)
        gen_edt_args.extend(vendor_prefix_args)
        gen_edt_args.extend([
            "--dts-out",
            rel_dts_debug,
            "--dtc-flags",
            "-Wno-simple_bus_reg",
        ])
        subprocess.run(
            gen_edt_args,
            env=_dts_subprocess_env(zephyr_base),
            cwd=output_dir,
            check=True,
        )
    else:
        tracker.add(gen_defines_py)
        cmd = [
            sys.executable,
            "-B",
            "-s",
            gen_defines_py,
            "--dts",
            rel_merged_dts,
            "--bindings-dirs",
        ]
        cmd.extend(bindings_dirs)
        cmd.extend([
            "--header-out",
            os.path.relpath(output_header, output_dir),
            "--dts-out",
            rel_dts_debug,
            "--edt-pickle-out",
            rel_edt_pickle,
            "--dtc-flags",
            "-Wno-simple_bus_reg",
        ])
        subprocess.run(
            cmd,
            env=_dts_subprocess_env(zephyr_base),
            cwd=output_dir,
            check=True,
        )

    _normalize_edt_pickle(output_edt_pickle_path, zephyr_base, output_dir)
    os.environ["EDT_PICKLE"] = output_edt_pickle_path
    return None


def generate_dts_headers(
    zephyr_base, output_dir, edt_pickle_path, *, tracker, edt=None
):
    output_header = os.path.join(output_dir, "zephyr", "devicetree_generated.h")
    if os.path.exists(output_header):
        return
    gen_defines_py = os.path.abspath(
        os.path.join(zephyr_base, "scripts", "dts", "gen_defines.py")
    )
    tracker.add(gen_defines_py, *kconfig_utils.dts_python_sources(zephyr_base))
    os.makedirs(os.path.dirname(output_header), exist_ok=True)

    rel_edt_pickle = os.path.relpath(edt_pickle_path, output_dir)
    rel_header = os.path.relpath(output_header, output_dir)

    if (
        not _is_mock(subprocess.run)
        and os.path.isfile(gen_defines_py)
        and (edt is not None or os.path.isfile(edt_pickle_path))
    ):
        _ensure_dts_sys_path(zephyr_base)
        import gen_defines

        prev_argv = sys.argv
        prev_pickle = gen_defines.pickle
        edt_pickle_arg = (
            rel_edt_pickle
            if os.path.isfile(edt_pickle_path)
            else os.devnull
        )
        try:
            sys.argv = [
                gen_defines_py,
                "--edt-pickle",
                edt_pickle_arg,
                "--header-out",
                rel_header,
            ]
            if edt is not None:
                gen_defines.pickle = types.SimpleNamespace(load=lambda _f: edt)
            with _chdir(output_dir):
                gen_defines.main()
        finally:
            gen_defines.pickle = prev_pickle
            sys.argv = prev_argv
        return

    cmd = [
        sys.executable,
        "-B",
        "-s",
        gen_defines_py,
        "--edt-pickle",
        rel_edt_pickle,
        "--header-out",
        rel_header,
    ]

    subprocess.run(
        cmd, env=_dts_subprocess_env(zephyr_base), cwd=output_dir, check=True
    )

def get_conf_files(args, board_dir, *, tracker, resolved_shields=None):
    board_name = os.environ["BOARD"]
    board_qualifiers = os.environ.get("BOARD_QUALIFIERS", "").lstrip("/")
    board_revision = os.environ.get("BOARD_REVISION", "")

    conf_files = []

    # 1 & 2. Base and qualified board defconfigs (HWM v2) using shared candidate logic
    for cand in discovery_utils.get_app_board_override_candidates(board_name, board_qualifiers, "", "defconfig", sep="_"):
        cand_path = os.path.join(board_dir, cand)
        tracker.add(cand_path)
        if os.path.exists(cand_path) and cand_path not in conf_files:
            conf_files.append(cand_path)

    # 3. Revision defconfig in board directory
    rev_defconfigs = discovery_utils.get_board_revision_defconfigs(
        board_dir, board_name, board_qualifiers, board_revision
    )
    tracker.add(*discovery_utils.get_board_revision_defconfig_candidates(
        board_dir, board_name, board_qualifiers, board_revision
    ))
    for rev_defconfig in rev_defconfigs:
        if rev_defconfig not in conf_files:
            conf_files.append(rev_defconfig)

    eff_app_name = _resolve_effective_app_name(
        args.app_dir,
        getattr(args, "app_name", ""),
        getattr(args, "zephyr_base", ""),
        getattr(args, "helper_name", ""),
    )
    raw_sb_app_dir = getattr(args, "sysbuild_app_dir", None)
    is_sb_child = _is_sysbuild_child_domain(
        args.app_dir, raw_sb_app_dir, getattr(args, "helper_name", "")
    )
    config_dir = str(args.app_dir)
    if is_sb_child and eff_app_name:
        sb_img_dir_probe = os.path.join(str(raw_sb_app_dir), "sysbuild", eff_app_name)
        sb_img_prj_probe = os.path.join(sb_img_dir_probe, "prj.conf")
        tracker.add(sb_img_prj_probe)
        if os.path.isfile(sb_img_prj_probe):
            config_dir = sb_img_dir_probe

    # 4. Base application (or sysbuild/<image>) prj.conf and Kconfig
    prj_conf = os.path.join(config_dir, "prj.conf")
    tracker.add(prj_conf, os.path.join(args.app_dir, "Kconfig"))
    if os.path.exists(prj_conf):
        conf_files.append(prj_conf)

    # 4b. Board-level app-named conf in board_dir (e.g., <board_dir>/mcuboot.conf),
    # merged after prj.conf so board defaults override upstream prj.conf.
    if board_dir and eff_app_name:
        board_app_conf = os.path.join(board_dir, f"{eff_app_name}.conf")
        tracker.add(board_app_conf)
        if os.path.exists(board_app_conf) and board_app_conf not in conf_files:
            conf_files.append(board_app_conf)

    # 5. Application (or sysbuild/<image>) board conf candidates
    app_boards_dir = os.path.join(config_dir, "boards")
    for conf_file in discovery_utils.get_app_board_override_candidates(
        board_name, board_qualifiers, board_revision, "conf"
    ):
        conf_path = os.path.join(app_boards_dir, conf_file)
        tracker.add(conf_path)
        if os.path.exists(conf_path) and conf_path not in conf_files:
            conf_files.append(conf_path)
    if is_sb_child and eff_app_name:
        sb_img_dir = os.path.join(str(raw_sb_app_dir), "sysbuild", eff_app_name)
        if os.path.abspath(config_dir) != os.path.abspath(sb_img_dir):
            for cand_file in discovery_utils.get_app_board_override_candidates(
                board_name, board_qualifiers, board_revision, "conf"
            ):
                cand_path = os.path.join(sb_img_dir, "boards", cand_file)
                tracker.add(cand_path)
                if os.path.exists(cand_path) and cand_path not in conf_files:
                    conf_files.append(cand_path)

    # 5b. Shield conf fragments (<shield_dir>/<shield>.conf, boards/<cand>.conf, boards/<shield>/<cand>.conf)
    shields = _extract_shields(args)
    if shields or resolved_shields:
        if resolved_shields is None:
            zb_val = getattr(args, "zephyr_base", "")
            zephyr_base_str = (
                str(zb_val) if isinstance(zb_val, (str, os.PathLike)) else ""
            )
            resolved_shields, _ = discovery_utils.resolve_shields(
                shields,
                zephyr_base_str,
                _list_attr(args, "oot_dts_roots"),
                _list_attr(args, "modules"),
                tracker=tracker,
            )
        for shield_conf in discovery_utils.get_shield_confs(
            resolved_shields,
            board_name,
            board_qualifiers,
            board_revision,
            tracker=tracker,
        ):
            if shield_conf not in conf_files:
                conf_files.append(shield_conf)

    # 6. Companion / bootloader EXTRA_CONF_FILE fragments in <sysbuild_app_dir>/sysbuild/
    if is_sb_child and eff_app_name:
        sb_dir = os.path.join(str(raw_sb_app_dir), "sysbuild")
        sb_conf_cands = [os.path.join(sb_dir, f"{eff_app_name}.conf")]
        if board_revision:
            sb_conf_cands.append(
                os.path.join(sb_dir, f"{eff_app_name}_{board_revision}.conf")
            )
        for cand_path in sb_conf_cands:
            tracker.add(cand_path)
            if os.path.exists(cand_path) and cand_path not in conf_files:
                conf_files.append(cand_path)

    return conf_files


def _align_up(num, align):
    if align <= 1:
        return num
    return ((num + align - 1) // align) * align


def _get_nvm_partition_geometry(part_node):
    """Returns (partition_size, erase_block_size, write_block_size) for an EDT partition node."""
    regs = getattr(part_node, "regs", None) or ()
    part_size = int(regs[0].size) if regs and getattr(regs[0], "size", None) is not None else None

    nvm_dev = None
    cur = getattr(part_node, "parent", None)
    while cur is not None:
        compats = getattr(cur, "compats", None) or ()
        if "soc-nv-flash" in compats:
            nvm_dev = cur
            break
        if "fixed-partitions" in compats:
            nvm_dev = getattr(cur, "parent", None)
            break
        cur = getattr(cur, "parent", None)

    erase_size = None
    write_size = None
    if nvm_dev is not None:
        props = getattr(nvm_dev, "props", None) or {}
        erase_prop = props.get("erase-block-size")
        if erase_prop is not None and getattr(erase_prop, "val", None) is not None:
            erase_size = int(erase_prop.val)
        write_prop = props.get("write-block-size")
        if write_prop is not None and getattr(write_prop, "val", None) is not None:
            write_size = int(write_prop.val)

    return part_size, erase_size, write_size


def _compute_mcuboot_min_sectors(edt, single_slot=False):
    """Computes MIN_SECTOR_COUNT matching boot/zephyr/CMakeLists.txt."""
    if edt is None:
        return None
    label2node = getattr(edt, "label2node", None) or {}
    slot0 = label2node.get("slot0_partition")
    if slot0 is None:
        return None
    slot0_size, erase0, _ = _get_nvm_partition_geometry(slot0)
    min_sectors = 0
    if slot0_size and erase0 and erase0 > 0:
        min_sectors = slot0_size // erase0
    if not single_slot:
        slot1 = label2node.get("slot1_partition")
        if slot1 is not None:
            slot1_size, erase1, _ = _get_nvm_partition_geometry(slot1)
            if slot1_size and erase1 and erase1 > 0:
                min_sectors = max(min_sectors, slot1_size // erase1)
    return min_sectors if min_sectors > 0 else None


def _resolve_sysbuild_yml_path(sb_app_dir, raw_path):
    """Resolves a conf/overlay path from sysbuild.yml relative to sb_app_dir or workspace root."""
    if not isinstance(raw_path, str):
        return None
    s = raw_path.strip()
    if not s:
        return None
    if s.startswith("//"):
        rel = s[2:].lstrip(":").replace(":", "/")
        cur = os.path.abspath(str(sb_app_dir))
        while True:
            if any(
                os.path.isfile(os.path.join(cur, marker))
                for marker in ("MODULE.bazel", "WORKSPACE.bazel", "WORKSPACE")
            ):
                return os.path.join(cur, rel)
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
        return os.path.join(os.path.abspath(str(sb_app_dir)), rel)
    if os.path.isabs(s):
        return s
    return os.path.join(os.path.abspath(str(sb_app_dir)), s.lstrip(":"))


def _read_mcuboot_conf_overrides(
    board_dir,
    sb_app_dir,
    board_name,
    board_qualifiers,
    board_revision,
    *,
    modules=(),
    extra_conf_files=(),
    sysbuild_conf_path=None,
    mcuboot_helper_names=("mcuboot",),
    tracker,
):
    """Reads MCUboot sector/trailer overrides from module, board, and sysbuild conf files."""
    cands = []
    mcuboot_boot_zephyr = None
    for mod in modules or ():
        cand_bz = os.path.join(str(mod), "boot", "zephyr")
        cand_prj = os.path.join(cand_bz, "prj.conf")
        tracker.add(cand_prj)
        if os.path.isfile(cand_prj):
            mcuboot_boot_zephyr = cand_bz
            break

    sb_img_prj = None
    if sb_app_dir:
        sb_dir = os.path.join(str(sb_app_dir), "sysbuild")
        sb_img_dir = os.path.join(sb_dir, "mcuboot")
        cand_sb_prj = os.path.join(sb_img_dir, "prj.conf")
        tracker.add(cand_sb_prj)
        if os.path.isfile(cand_sb_prj):
            sb_img_prj = cand_sb_prj

    if sb_img_prj:
        cands.append(sb_img_prj)
    elif mcuboot_boot_zephyr:
        cands.append(os.path.join(mcuboot_boot_zephyr, "prj.conf"))

    if board_dir:
        cands.append(os.path.join(board_dir, "mcuboot.conf"))

    if sb_img_prj:
        if board_name:
            for cand_file in discovery_utils.get_app_board_override_candidates(
                board_name, board_qualifiers, board_revision, "conf"
            ):
                cands.append(os.path.join(os.path.dirname(sb_img_prj), "boards", cand_file))
    elif mcuboot_boot_zephyr and board_name:
        for cand_file in discovery_utils.get_app_board_override_candidates(
            board_name, board_qualifiers, board_revision, "conf"
        ):
            cands.append(os.path.join(mcuboot_boot_zephyr, "boards", cand_file))

    if sb_app_dir:
        sb_dir = os.path.join(str(sb_app_dir), "sysbuild")
        sb_img_dir = os.path.join(sb_dir, "mcuboot")
        if not sb_img_prj and board_name:
            for cand_file in discovery_utils.get_app_board_override_candidates(
                board_name, board_qualifiers, board_revision, "conf"
            ):
                cands.append(os.path.join(sb_img_dir, "boards", cand_file))
        cands.append(os.path.join(sb_dir, "mcuboot.conf"))
        if board_revision:
            cands.append(os.path.join(sb_dir, f"mcuboot_{board_revision}.conf"))

    for extra_cf in extra_conf_files or ():
        if extra_cf and extra_cf not in cands:
            cands.append(extra_cf)

    state = {
        "max_sectors_auto": True,
        "max_img_sectors": None,
        "swap_save_enctlv": False,
        "rsa_len": 2048,
    }

    def _apply_conf_line(line):
        if not line:
            return
        if re.match(r"^#\s*CONFIG_BOOT_MAX_IMG_SECTORS_AUTO\s+is\s+not\s+set\b", line):
            state["max_sectors_auto"] = False
            return
        if re.match(r"^#\s*CONFIG_BOOT_SWAP_SAVE_ENCTLV\s+is\s+not\s+set\b", line):
            state["swap_save_enctlv"] = False
            return
        if line.startswith("#") or "=" not in line:
            return
        key, raw_val = line.split("=", 1)
        key = key.strip()
        val = raw_val.split("#", 1)[0].strip()
        if key == "CONFIG_BOOT_MAX_IMG_SECTORS_AUTO":
            state["max_sectors_auto"] = (val == "y")
        elif key == "CONFIG_BOOT_MAX_IMG_SECTORS":
            try:
                state["max_img_sectors"] = int(val, 0)
            except ValueError:
                pass
        elif key == "CONFIG_BOOT_SWAP_SAVE_ENCTLV":
            state["swap_save_enctlv"] = (val == "y")
        elif key == "CONFIG_BOOT_SIGNATURE_TYPE_RSA_LEN":
            try:
                state["rsa_len"] = int(val, 0)
            except ValueError:
                pass

    for path in cands:
        tracker.add(path)
        if not os.path.isfile(path):
            continue
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for raw in f:
                _apply_conf_line(raw.strip())

    if sysbuild_conf_path:
        tracker.add(sysbuild_conf_path)
        if os.path.isfile(sysbuild_conf_path):
            domains = set(mcuboot_helper_names or ("mcuboot",))
            domains.add("mcuboot")
            with open(sysbuild_conf_path, "r", encoding="utf-8", errors="ignore") as f:
                for raw in f:
                    line = raw.strip()
                    if not line:
                        continue
                    m_unset = re.match(
                        r"^#\s*([a-zA-Z0-9_]+)_(CONFIG_[a-zA-Z0-9_]+)\s+is\s+not\s+set\b",
                        line,
                    )
                    if m_unset and m_unset.group(1) in domains:
                        _apply_conf_line(f"# {m_unset.group(2)} is not set")
                        continue
                    m_set = re.match(
                        r"^([a-zA-Z0-9_]+)_(CONFIG_[a-zA-Z0-9_]+)=(.*)$", line
                    )
                    if m_set and m_set.group(1) in domains:
                        _apply_conf_line(f"{m_set.group(2)}={m_set.group(3)}")

    return (
        state["max_sectors_auto"],
        state["max_img_sectors"],
        state["swap_save_enctlv"],
        state["rsa_len"],
    )


def compute_mcuboot_footer_sizes(
    sb_kconf,
    edt,
    *,
    max_sectors_auto=True,
    max_img_sectors=None,
    swap_save_enctlv=False,
    rsa_len=2048,
):
    """Computes (ROM_END_OFFSET, MCUBOOT_UPDATE_FOOTER_SIZE) matching MCUboot sysbuild CMake."""
    if edt is None:
        return None
    label2node = getattr(edt, "label2node", None) or {}
    slot0 = label2node.get("slot0_partition")
    if slot0 is None:
        return None

    def sb_bool(name):
        sym = sb_kconf.syms.get(name)
        return sym is not None and sym.str_value == "y"

    if not sb_bool("BOOTLOADER_MCUBOOT"):
        return None

    is_single = sb_bool("MCUBOOT_MODE_SINGLE_APP")
    is_single_ram = sb_bool("MCUBOOT_MODE_SINGLE_APP_RAM_LOAD")
    is_fw_updater = sb_bool("MCUBOOT_MODE_FIRMWARE_UPDATER")
    is_swap_scratch = sb_bool("MCUBOOT_MODE_SWAP_SCRATCH")
    is_swap_move = sb_bool("MCUBOOT_MODE_SWAP_USING_MOVE") or sb_bool(
        "MCUBOOT_MODE_SWAP_WITHOUT_SCRATCH"
    )
    is_swap_offset = sb_bool("MCUBOOT_MODE_SWAP_USING_OFFSET")
    is_upgrade_only = sb_bool("MCUBOOT_MODE_OVERWRITE_ONLY")
    is_direct_xip = sb_bool("MCUBOOT_MODE_DIRECT_XIP") or sb_bool(
        "MCUBOOT_MODE_DIRECT_XIP_WITH_REVERT"
    )
    is_ram_load = sb_bool("MCUBOOT_MODE_RAM_LOAD") or sb_bool(
        "MCUBOOT_MODE_RAM_LOAD_WITH_REVERT"
    )

    if is_single_ram or not any((
        is_single,
        is_fw_updater,
        is_swap_scratch,
        is_swap_move,
        is_swap_offset,
        is_upgrade_only,
        is_direct_xip,
        is_ram_load,
    )):
        return (0, 0)

    _, erase0, write0 = _get_nvm_partition_geometry(slot0)
    erase1 = None
    write1 = None
    if not is_single:
        slot1 = label2node.get("slot1_partition")
        if slot1 is not None:
            _, erase1, write1 = _get_nvm_partition_geometry(slot1)

    defined_erases = [x for x in (erase0, erase1) if x is not None and x > 0]
    erase_size = max(defined_erases) if defined_erases else 1
    defined_writes = [x for x in (write0, write1) if x is not None and x > 0]
    write_size = max(defined_writes) if defined_writes else 8
    max_align_size = max(8, write_size)

    boot_magic_size = _align_up(16, write_size)
    if sb_bool("BOOT_SIGNATURE_TYPE_RSA"):
        boot_tlv_estimate = 464 if rsa_len == 3072 else 336
    elif sb_bool("BOOT_SIGNATURE_TYPE_ECDSA_P256"):
        boot_tlv_estimate = 150
    elif sb_bool("BOOT_SIGNATURE_TYPE_ED25519"):
        boot_tlv_estimate = 144
    else:
        boot_tlv_estimate = 40

    key_size = 0
    if sb_bool("BOOT_ENCRYPTION"):
        boot_enc_key_size = 16
        if swap_save_enctlv and not is_single:
            if sb_bool("BOOT_SIGNATURE_TYPE_RSA"):
                key_size = 256
            elif sb_bool("BOOT_SIGNATURE_TYPE_ECDSA_P256"):
                key_size = 65 + 32 + boot_enc_key_size
            elif sb_bool("BOOT_SIGNATURE_TYPE_ED25519"):
                key_size = 32 + 32 + boot_enc_key_size
            else:
                key_size = boot_enc_key_size
        else:
            key_size = boot_enc_key_size
        key_size = _align_up(key_size, max_align_size) * 2

    boot_swap_data_size = 0 if (is_single or is_fw_updater) else max_align_size * 4

    slot_min_sectors = _compute_mcuboot_min_sectors(edt, single_slot=is_single) or 0
    if max_sectors_auto and slot_min_sectors > 0:
        sectors = slot_min_sectors
    elif not max_sectors_auto and max_img_sectors:
        sectors = max_img_sectors
    else:
        sectors = 128

    if is_swap_scratch or is_swap_move:
        boot_status_data_size = sectors * (3 * write_size)
    elif is_swap_offset:
        boot_status_data_size = sectors * (2 * write_size)
    else:
        boot_status_data_size = 0

    trailer_size = (
        key_size + boot_magic_size + boot_swap_data_size + boot_status_data_size
    )
    if is_swap_move or is_swap_offset:
        trailer_size = _align_up(trailer_size, erase_size)

    required_size = trailer_size + boot_tlv_estimate
    if is_single or is_fw_updater:
        required_upgrade_size = 0
    else:
        required_upgrade_size = (
            boot_magic_size + boot_swap_data_size + boot_status_data_size
        )
        if is_swap_move or is_swap_offset:
            required_upgrade_size = _align_up(required_upgrade_size, erase_size)

    if is_swap_move:
        required_size += erase_size
        required_upgrade_size += erase_size

    return (required_size, required_upgrade_size)


def translate_sysbuild_kconfig_to_domain(sb_kconf, image_type):
    """Translates resolved SB_CONFIG_* symbols to domain CONFIG_* lines.

    Mirrors Zephyr's share/sysbuild/image_configurations/*_image_default.cmake.
    """
    lines = []

    def sb_bool(name):
        sym = sb_kconf.syms.get(name)
        return sym is not None and sym.str_value == "y"

    def sb_str(name):
        sym = sb_kconf.syms.get(name)
        return sym.str_value if sym is not None else ""

    def sb_has_user_value(name):
        sym = sb_kconf.syms.get(name)
        return sym is not None and sym.user_value is not None

    def set_bool(config_name, val):
        if val:
            lines.append(f"CONFIG_{config_name}=y")
        else:
            lines.append(f"# CONFIG_{config_name} is not set")

    def set_str(config_name, val):
        lines.append(f'CONFIG_{config_name}="{val}"')

    def set_int(config_name, val):
        lines.append(f"CONFIG_{config_name}={val}")

    # 1. ALL_image_default.cmake
    if sb_bool("COMPILER_WARNINGS_AS_ERRORS"):
        set_bool("COMPILER_WARNINGS_AS_ERRORS", True)

    # 2. MAIN_image_default.cmake
    if image_type == "MAIN":
        if sb_bool("BOOTLOADER_MCUBOOT"):
            set_bool("BOOTLOADER_MCUBOOT", True)
            sig_key = sb_str("BOOT_SIGNATURE_KEY_FILE")
            if sig_key:
                set_str("MCUBOOT_SIGNATURE_KEY_FILE", sig_key.split(",")[0])
            enc_key = sb_str("BOOT_ENCRYPTION_KEY_FILE")
            if enc_key:
                set_str("MCUBOOT_ENCRYPTION_KEY_FILE", enc_key)

            if sb_str("SIGNATURE_TYPE") == "NONE" or sb_bool("BOOT_SIGNATURE_TYPE_NONE"):
                set_bool("MCUBOOT_GENERATE_UNSIGNED_IMAGE", True)
            else:
                set_bool("MCUBOOT_GENERATE_UNSIGNED_IMAGE", False)

            if sb_bool("MCUBOOT_MODE_SINGLE_APP"):
                set_bool("MCUBOOT_BOOTLOADER_MODE_SINGLE_APP", True)
            elif sb_bool("MCUBOOT_MODE_SWAP_USING_OFFSET"):
                set_bool("MCUBOOT_BOOTLOADER_MODE_SWAP_USING_OFFSET", True)
            elif sb_bool("MCUBOOT_MODE_SWAP_USING_MOVE") or sb_bool("MCUBOOT_MODE_SWAP_WITHOUT_SCRATCH"):
                set_bool("MCUBOOT_BOOTLOADER_MODE_SWAP_USING_MOVE", True)
            elif sb_bool("MCUBOOT_MODE_SWAP_SCRATCH"):
                set_bool("MCUBOOT_BOOTLOADER_MODE_SWAP_SCRATCH", True)
            elif sb_bool("MCUBOOT_MODE_OVERWRITE_ONLY"):
                set_bool("MCUBOOT_BOOTLOADER_MODE_OVERWRITE_ONLY", True)
            elif sb_bool("MCUBOOT_MODE_DIRECT_XIP"):
                set_bool("MCUBOOT_BOOTLOADER_MODE_DIRECT_XIP", True)
            elif sb_bool("MCUBOOT_MODE_DIRECT_XIP_WITH_REVERT"):
                set_bool("MCUBOOT_BOOTLOADER_MODE_DIRECT_XIP_WITH_REVERT", True)
            elif sb_bool("MCUBOOT_MODE_RAM_LOAD"):
                set_bool("MCUBOOT_BOOTLOADER_MODE_RAM_LOAD", True)
                if not sb_bool("MCUBOOT_RAM_LOAD_ALLOW_XIP"):
                    set_bool("XIP", False)
                    set_int("FLASH_SIZE", 0)
            elif sb_bool("MCUBOOT_MODE_RAM_LOAD_WITH_REVERT"):
                set_bool("MCUBOOT_BOOTLOADER_MODE_RAM_LOAD_WITH_REVERT", True)
                if not sb_bool("MCUBOOT_RAM_LOAD_ALLOW_XIP"):
                    set_bool("XIP", False)
                    set_int("FLASH_SIZE", 0)
            elif sb_bool("MCUBOOT_MODE_SINGLE_APP_RAM_LOAD"):
                set_bool("MCUBOOT_BOOTLOADER_MODE_SINGLE_APP_RAM_LOAD", True)
            elif sb_bool("MCUBOOT_MODE_FIRMWARE_UPDATER"):
                set_bool("MCUBOOT_BOOTLOADER_MODE_FIRMWARE_UPDATER", True)
                if sb_bool("MCUBOOT_MODE_FIRMWARE_UPDATER_BOOT_MODE_ENTRANCE"):
                    set_bool("REBOOT", True)
                    set_bool("RETAINED_MEM", True)
                    set_bool("RETENTION", True)
                    set_bool("RETENTION_BOOT_MODE", True)

            if sb_bool("BOOT_ENCRYPTION"):
                if sb_bool("BOOT_ENCRYPTION_ALG_AES_128"):
                    set_bool("MCUBOOT_ENCRYPTION_ALG_AES_128", True)
                elif sb_bool("BOOT_ENCRYPTION_ALG_AES_256"):
                    set_bool("MCUBOOT_ENCRYPTION_ALG_AES_256", True)
        elif sb_has_user_value("BOOTLOADER_MCUBOOT") or sb_has_user_value("BOOTLOADER_NONE"):
            set_bool("BOOTLOADER_MCUBOOT", False)

    # 3. BOOTLOADER_image_default.cmake
    elif image_type == "BOOTLOADER":
        set_bool("SINGLE_APPLICATION_SLOT", sb_bool("MCUBOOT_MODE_SINGLE_APP"))
        set_bool("BOOT_SWAP_USING_OFFSET", sb_bool("MCUBOOT_MODE_SWAP_USING_OFFSET"))
        set_bool("BOOT_SWAP_USING_SCRATCH", sb_bool("MCUBOOT_MODE_SWAP_SCRATCH"))
        set_bool("BOOT_UPGRADE_ONLY", sb_bool("MCUBOOT_MODE_OVERWRITE_ONLY"))
        set_bool(
            "BOOT_SWAP_USING_MOVE",
            sb_bool("MCUBOOT_MODE_SWAP_USING_MOVE") or sb_bool("MCUBOOT_MODE_SWAP_WITHOUT_SCRATCH"),
        )
        set_bool(
            "BOOT_DIRECT_XIP",
            sb_bool("MCUBOOT_MODE_DIRECT_XIP") or sb_bool("MCUBOOT_MODE_DIRECT_XIP_WITH_REVERT"),
        )
        set_bool(
            "BOOT_RAM_LOAD",
            sb_bool("MCUBOOT_MODE_RAM_LOAD") or sb_bool("MCUBOOT_MODE_RAM_LOAD_WITH_REVERT"),
        )
        set_bool("BOOT_FIRMWARE_LOADER", sb_bool("MCUBOOT_MODE_FIRMWARE_UPDATER"))
        set_bool("SINGLE_APPLICATION_SLOT_RAM_LOAD", sb_bool("MCUBOOT_MODE_SINGLE_APP_RAM_LOAD"))

        if sb_bool("MCUBOOT_MODE_FIRMWARE_UPDATER") and sb_bool("MCUBOOT_MODE_FIRMWARE_UPDATER_BOOT_MODE_ENTRANCE"):
            set_bool("RETAINED_MEM", True)
            set_bool("RETENTION", True)
            set_bool("RETENTION_BOOT_MODE", True)
            set_bool("BOOT_FIRMWARE_LOADER_BOOT_MODE", True)

        set_bool("BOOT_DIRECT_XIP_REVERT", sb_bool("MCUBOOT_MODE_DIRECT_XIP_WITH_REVERT"))
        set_bool("BOOT_RAM_LOAD_REVERT", sb_bool("MCUBOOT_MODE_RAM_LOAD_WITH_REVERT"))

        sig_key = sb_str("BOOT_SIGNATURE_KEY_FILE")
        if sig_key or sb_has_user_value("BOOT_SIGNATURE_KEY_FILE"):
            if sb_bool("BOOT_SIGNATURE_TYPE_NONE"):
                set_str("BOOT_SIGNATURE_KEY_FILE", "")
            else:
                set_str("BOOT_SIGNATURE_KEY_FILE", sig_key)

        set_bool("BOOT_SIGNATURE_TYPE_NONE", sb_bool("BOOT_SIGNATURE_TYPE_NONE"))
        set_bool("BOOT_SIGNATURE_TYPE_RSA", sb_bool("BOOT_SIGNATURE_TYPE_RSA"))
        set_bool("BOOT_SIGNATURE_TYPE_ECDSA_P256", sb_bool("BOOT_SIGNATURE_TYPE_ECDSA_P256"))
        set_bool("BOOT_SIGNATURE_TYPE_ED25519", sb_bool("BOOT_SIGNATURE_TYPE_ED25519"))

        if sb_bool("BOOT_ENCRYPTION"):
            set_bool("BOOT_ENCRYPT_IMAGE", True)
            enc_key = sb_str("BOOT_ENCRYPTION_KEY_FILE")
            if enc_key or sb_has_user_value("BOOT_ENCRYPTION_KEY_FILE"):
                set_str("BOOT_ENCRYPTION_KEY_FILE", enc_key)
            if sb_bool("BOOT_ENCRYPTION_ALG_AES_128"):
                set_bool("BOOT_ENCRYPT_ALG_AES_128", True)
            elif sb_bool("BOOT_ENCRYPTION_ALG_AES_256"):
                set_bool("BOOT_ENCRYPT_ALG_AES_256", True)

    # 4. FIRMWARE_LOADER_image_default.cmake
    elif image_type == "FIRMWARE_LOADER":
        set_bool("BOOTLOADER_MCUBOOT", sb_bool("BOOTLOADER_MCUBOOT"))
        sig_key = sb_str("BOOT_SIGNATURE_KEY_FILE")
        if sig_key:
            set_str("MCUBOOT_SIGNATURE_KEY_FILE", sig_key.split(",")[0])
        enc_key = sb_str("BOOT_ENCRYPTION_KEY_FILE")
        if enc_key:
            set_str("MCUBOOT_ENCRYPTION_KEY_FILE", enc_key)
        if sb_str("SIGNATURE_TYPE") == "NONE" or sb_bool("BOOT_SIGNATURE_TYPE_NONE"):
            set_bool("MCUBOOT_GENERATE_UNSIGNED_IMAGE", True)
        else:
            set_bool("MCUBOOT_GENERATE_UNSIGNED_IMAGE", False)
        set_bool("MCUBOOT_BOOTLOADER_MODE_FIRMWARE_UPDATER", True)

    return lines


def generate_sysbuild_forced_config(
    zephyr_base,
    args,
    output_dir,
    board_dir,
    *,
    tracker,
    edt=None,
    mcuboot_footer_out=None,
):
    """Evaluates share/sysbuild/Kconfig and writes .config.sysbuild if applicable."""
    sysbuild_kconfig = os.path.join(zephyr_base, "share", "sysbuild", "Kconfig")
    tracker.add(sysbuild_kconfig)
    if not os.path.exists(sysbuild_kconfig):
        return None

    raw_app_name = getattr(args, "app_name", "")
    app_name = raw_app_name if isinstance(raw_app_name, str) else ""
    raw_helper_name = getattr(args, "helper_name", "")
    helper_name = raw_helper_name if isinstance(raw_helper_name, str) else ""
    abs_app_dir = os.path.abspath(args.app_dir).replace("\\", "/")
    abs_zephyr_base = os.path.abspath(zephyr_base).replace("\\", "/").rstrip("/")
    is_in_tree_test_or_sample = abs_app_dir.startswith(
        (abs_zephyr_base + "/tests/", abs_zephyr_base + "/samples/")
    )
    raw_sb_app_dir = getattr(args, "sysbuild_app_dir", None)
    has_parent_sb_app = _is_sysbuild_child_domain(
        args.app_dir, raw_sb_app_dir, helper_name
    )
    if not is_in_tree_test_or_sample and (
        app_name == "mcuboot"
        or helper_name == "mcuboot"
        or _is_mcuboot_app_dir(abs_app_dir)
    ):
        image_type = "BOOTLOADER"
    elif not is_in_tree_test_or_sample and (
        app_name == "firmware_loader" or helper_name == "firmware_loader"
    ):
        image_type = "FIRMWARE_LOADER"
    elif has_parent_sb_app:
        image_type = "COMPANION"
    else:
        image_type = "MAIN"

    sb_app_dir = (
        raw_sb_app_dir
        if isinstance(raw_sb_app_dir, str) and raw_sb_app_dir
        else args.app_dir
    )
    app_kconfig_sysbuild = os.path.join(sb_app_dir, "Kconfig.sysbuild")
    app_sysbuild_conf = os.path.join(sb_app_dir, "sysbuild.conf")
    board_kconfig_sysbuild = os.path.join(board_dir, "Kconfig.sysbuild")
    tracker.add(app_kconfig_sysbuild, app_sysbuild_conf, board_kconfig_sysbuild)

    board_name = os.environ.get("BOARD", "")
    board_qualifiers = os.environ.get("BOARD_QUALIFIERS", "").lstrip("/")
    board_revision = os.environ.get("BOARD_REVISION", "")
    sysbuild_yml_candidates = [os.path.join(sb_app_dir, "sysbuild.yml")]
    if board_name:
        for cand in discovery_utils.get_app_board_override_candidates(
            board_name, board_qualifiers, board_revision, "sysbuild.yml"
        ):
            sysbuild_yml_candidates.append(os.path.join(sb_app_dir, "boards", cand))
    for yml_cand in sysbuild_yml_candidates:
        tracker.add(yml_cand)

    has_sysbuild_yml = False
    uses_mcuboot = image_type == "BOOTLOADER"
    merged_helpers = {}
    for yml_cand in sysbuild_yml_candidates:
        if os.path.exists(yml_cand):
            try:
                import yaml
                with open(yml_cand, "r", encoding="utf-8") as yf:
                    ydata = yaml.safe_load(yf)
                if (
                    isinstance(ydata, dict)
                    and isinstance(ydata.get("helpers"), dict)
                    and ydata["helpers"]
                ):
                    has_sysbuild_yml = True
                    for h_name, h_cfg in ydata["helpers"].items():
                        merged_helpers[h_name] = h_cfg
            except Exception:
                pass

    mcuboot_helper_names = []
    mcuboot_extra_confs = []
    for h_name, h_cfg in merged_helpers.items():
        h_target = h_cfg.get("target", "") if isinstance(h_cfg, dict) else ""
        if "mcuboot" in str(h_name).lower() or "mcuboot" in str(h_target).lower():
            uses_mcuboot = True
            mcuboot_helper_names.append(str(h_name))
            if isinstance(h_cfg, dict) and isinstance(h_cfg.get("conf_fragments"), list):
                for cf in h_cfg["conf_fragments"]:
                    resolved_cf = _resolve_sysbuild_yml_path(sb_app_dir, cf)
                    if resolved_cf and resolved_cf not in mcuboot_extra_confs:
                        mcuboot_extra_confs.append(resolved_cf)

    raw_forced_fragments = getattr(args, "forced_conf_fragments", None)
    has_forced_fragments = (
        bool(raw_forced_fragments)
        if isinstance(raw_forced_fragments, (list, tuple))
        else False
    )

    if image_type in ("BOOTLOADER", "FIRMWARE_LOADER"):
        sysbuild_active = (
            os.path.exists(board_kconfig_sysbuild)
            or has_sysbuild_yml
            or os.path.exists(app_kconfig_sysbuild)
            or os.path.exists(app_sysbuild_conf)
            or has_forced_fragments
        )
    else:
        sysbuild_active = (
            has_sysbuild_yml
            or os.path.exists(app_kconfig_sysbuild)
            or os.path.exists(app_sysbuild_conf)
            or has_forced_fragments
        )

    if not sysbuild_active:
        return None

    import kconfiglib

    sb_root = app_kconfig_sysbuild if os.path.exists(app_kconfig_sysbuild) else sysbuild_kconfig
    prev_config_prefix = os.environ.get("CONFIG_")
    prev_app_src_dir = os.environ.get("APPLICATION_SOURCE_DIR")
    os.environ["CONFIG_"] = "SB_CONFIG_"
    os.environ["APPLICATION_SOURCE_DIR"] = os.path.abspath(sb_app_dir)
    try:
        with kconfig_utils.record_kconfig_sources(kconfiglib, tracker):
            sb_kconf = kconfiglib.Kconfig(sb_root, warn_to_stderr=False)
        sb_srctree = getattr(sb_kconf, "srctree", None)
        base_srctree = (
            sb_srctree
            if isinstance(sb_srctree, str) and sb_srctree
            else zephyr_base
        )
        for kfile in getattr(sb_kconf, "kconfig_filenames", []):
            tracker.add(
                os.path.realpath(os.path.join(base_srctree, kfile))
            )
        if uses_mcuboot and "BOOTLOADER_MCUBOOT" in sb_kconf.syms:
            sb_kconf.syms["BOOTLOADER_MCUBOOT"].set_value("y")
        if os.path.exists(app_sysbuild_conf):
            sb_kconf.load_config(app_sysbuild_conf, replace=False)
    finally:
        if prev_config_prefix is None:
            os.environ.pop("CONFIG_", None)
        else:
            os.environ["CONFIG_"] = prev_config_prefix
        if prev_app_src_dir is None:
            os.environ.pop("APPLICATION_SOURCE_DIR", None)
        else:
            os.environ["APPLICATION_SOURCE_DIR"] = prev_app_src_dir

    lines = translate_sysbuild_kconfig_to_domain(sb_kconf, image_type)
    if image_type == "MAIN" and edt is not None and _is_enabled(sb_kconf, "BOOTLOADER_MCUBOOT"):
        max_sectors_auto, max_img_sectors, swap_save_enctlv, rsa_len = (
            _read_mcuboot_conf_overrides(
                board_dir,
                sb_app_dir,
                board_name,
                board_qualifiers,
                board_revision,
                modules=_list_attr(args, "modules"),
                extra_conf_files=mcuboot_extra_confs,
                sysbuild_conf_path=app_sysbuild_conf,
                mcuboot_helper_names=mcuboot_helper_names or ("mcuboot",),
                tracker=tracker,
            )
        )
        footer_sizes = compute_mcuboot_footer_sizes(
            sb_kconf,
            edt,
            max_sectors_auto=max_sectors_auto,
            max_img_sectors=max_img_sectors,
            swap_save_enctlv=swap_save_enctlv,
            rsa_len=rsa_len,
        )
        if footer_sizes is not None:
            rom_end_offset, update_footer_size = footer_sizes
            if isinstance(mcuboot_footer_out, dict):
                mcuboot_footer_out["rom_end_offset"] = rom_end_offset
                mcuboot_footer_out["update_footer_size"] = update_footer_size
            else:
                lines.append(f"CONFIG_ROM_END_OFFSET=0x{rom_end_offset:x}")
                lines.append(
                    f"CONFIG_MCUBOOT_UPDATE_FOOTER_SIZE=0x{update_footer_size:x}"
                )
    if not lines:
        return None

    forced_conf_path = os.path.join(output_dir, ".config.sysbuild")
    with open(forced_conf_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return forced_conf_path

def generate_config_c(kconf, output_dir, args):
    os.makedirs(os.path.join(output_dir, "zephyr"), exist_ok=True)
    with open(os.path.join(output_dir, "zephyr", "config.c"), "w") as f:
        f.write("/* AUTO-GENERATED by kconfig_gen_values.py, do not edit! */\n\n")
        f.write("#include <zephyr/toolchain.h>\n\n")
        f.write("GEN_ABS_SYM_BEGIN (_ConfigAbsSyms)\n")

        # Call scripts/build/generate_configs_dot_c.py methodology
        for sym in kconf.unique_defined_syms:
            if not sym.nodes:
                continue

            val = None
            # Import here because it's not available at the top level due to path setup.
            import kconfiglib
            if sym.type in [kconfiglib.BOOL, kconfiglib.TRISTATE]:
                if sym.str_value == "y":
                    val = "1"
            elif sym.type == kconfiglib.INT:
                if sym.str_value:
                    val = sym.str_value
            elif sym.type == kconfiglib.HEX:
                if sym.str_value:
                    val = "0x" + sym.str_value.replace("0x", "")
            elif sym.type == kconfiglib.STRING:
                if sym.str_value:
                    val = "1"

            if val is not None:
                f.write(f"GEN_ABSOLUTE_SYM_KCONFIG(CONFIG_{sym.name}, {val});\n")

        f.write("GEN_ABS_SYM_END\n")

def _is_enabled(kconf, name):
    sym = kconf.syms.get(name)
    return bool(sym and sym.str_value == "y")


def _get_int(kconf, name):
    sym = kconf.syms.get(name)
    if not sym or not sym.str_value:
        return 0
    try:
        return int(sym.str_value, 0)
    except ValueError:
        return 0


def _sum_kconfig_prefix(kconf, prefix):
    total = 0
    for sym in kconf.unique_defined_syms:
        if not sym.nodes or not sym.name.startswith(prefix):
            continue
        if sym.str_value:
            try:
                total += int(sym.str_value, 0)
            except ValueError:
                pass
    return total


def _get_zvfs_eventfd_size(kconf):
    if not (_is_enabled(kconf, "ZVFS") and _is_enabled(kconf, "ZVFS_EVENTFD")):
        return None
    eventfd_max = _get_int(kconf, "ZVFS_EVENTFD_MAX")
    if _is_enabled(kconf, "ZVFS_EVENTFD_IGNORE_MIN"):
        return eventfd_max
    eventfd_add_size_sum = _sum_kconfig_prefix(kconf, "ZVFS_EVENTFD_ADD_SIZE_")
    return max(eventfd_max, eventfd_add_size_sum)


def _get_zvfs_open_size(kconf):
    if not _is_enabled(kconf, "ZVFS"):
        return None
    open_max = _get_int(kconf, "ZVFS_OPEN_MAX")
    if _is_enabled(kconf, "ZVFS_OPEN_IGNORE_MIN"):
        return open_max
    add_size_sum = _sum_kconfig_prefix(kconf, "ZVFS_OPEN_ADD_SIZE_")
    return max(open_max, add_size_sum)


def _get_k_heap_mem_pool_size(kconf):
    if not _is_enabled(kconf, "KERNEL_MEM_POOL"):
        return 0
    heap_size = _get_int(kconf, "HEAP_MEM_POOL_SIZE")
    if _is_enabled(kconf, "HEAP_MEM_POOL_IGNORE_MIN"):
        return heap_size
    add_size_sum = _sum_kconfig_prefix(kconf, "HEAP_MEM_POOL_ADD_SIZE_")
    return max(heap_size, add_size_sum)


def generate_bazel_build(args, kconf, output_dir, kconfiglib):
    resolved_arch = "arm"
    for a in SUPPORTED_ARCHITECTURES:
        sym_name = "ARCH_POSIX" if a == "posix" else a.upper()
        sym = kconf.syms.get(sym_name)
        if sym and sym.str_value == "y":
            resolved_arch = a
            break

    if resolved_arch == "arm":
        # Fallback check for ARC if standard symbol is missing
        sym = kconf.syms.get("DT_HAS_SNPS_ARCEM_ENABLED")
        if sym and sym.str_value == "y":
            resolved_arch = "arc"

    arch_macro = "__arm__"
    if resolved_arch == "arm64":
        arch_macro = "__aarch64__"
    elif resolved_arch == "x86":
        arch_macro = "__i386__"
    elif resolved_arch == "riscv":
        arch_macro = "__riscv"

    soc_name = kconf.syms.get("SOC").str_value
    if not soc_name:
        # Try SOC_SERIES or other fallbacks if SOC is empty
        soc_name = kconf.syms.get("SOC_SERIES").str_value
    if not soc_name:
        soc_name = os.environ.get("BOARD", "unknown")

    target_name = kconfig_utils.sanitize_name_for_target(soc_name)
    print(f"DEBUG: soc_name={soc_name}, target_name={target_name}")

    has_app_version_h = os.path.isfile(
        os.path.join(output_dir, "zephyr", "app_version.h")
    )
    exported = [
        '"zephyr/autoconf.h"',
        '"zephyr/devicetree_generated.h"',
        '".config"',
        '"edt.pickle"',
    ]
    autoconf_hdrs = ['"zephyr/autoconf.h"']
    if has_app_version_h:
        exported.append('"zephyr/app_version.h"')
        autoconf_hdrs.append('"zephyr/app_version.h"')

    with open(os.path.join(output_dir, "BUILD.bazel"), "w") as f:
        f.write('load("@rules_cc//cc:defs.bzl", "cc_library")\n')
        f.write('load("@zephyr//bazel:cc_library.bzl", "zephyr_cc_library")\n')
        f.write('load("@bazel_skylib//rules/directory:directory.bzl", "directory")\n')
        f.write('package(default_visibility = ["//visibility:public"])\n\n')
        f.write(f'exports_files([{", ".join(exported)}])\n\n')

        f.write('cc_library(\n')
        f.write('    name = "devicetree_generated",\n')
        f.write('    hdrs = ["zephyr/devicetree_generated.h"],\n')
        f.write('    includes = ["zephyr", "."],\n')
        f.write(')\n\n')

        f.write('cc_library(\n')
        f.write('    name = "autoconf_library",\n')
        f.write(f'    hdrs = [{", ".join(autoconf_hdrs)}],\n')
        if has_app_version_h:
            f.write('    defines = ["HAS_APP_VERSION=1"],\n')
        f.write('    includes = ["zephyr", "."],\n')
        f.write('    deps = [":devicetree_generated"],\n')
        f.write(')\n\n')

        f.write('directory(\n')
        f.write('    name = "autoconf_dir",\n')
        f.write(f'    srcs = [{", ".join(autoconf_hdrs)}],\n')
        f.write(')\n\n')

        f.write('zephyr_cc_library(\n')
        f.write('    name = "autoconf_symbols",\n')
        f.write('    srcs = ["zephyr/config.c"],\n')
        f.write('    copts = ["-D%s"],\n' % arch_macro)
        f.write('    deps = [\n')
        f.write('        ":autoconf_library",\n')
        f.write('        "@zephyr//include:zephyr",\n')
        f.write('    ],\n')
        f.write(')\n\n')

        allowed_symbols = None
        kconfig_symbols_file = getattr(args, "kconfig_symbols_file", None)
        if isinstance(kconfig_symbols_file, (str, Path)) and os.path.exists(
            kconfig_symbols_file
        ):
            with open(kconfig_symbols_file, "r", encoding="utf-8") as sym_f:
                allowed_symbols = {
                    line.strip() for line in sym_f if line.strip()
                }

        flags_lines = []
        for sym in kconf.unique_defined_syms:
             if not sym.nodes:
                 continue

             sname = kconfig_utils.sanitize_name_for_target(sym.name)
             full_name = "CONFIG_" + sname
             if allowed_symbols is not None and full_name not in allowed_symbols:
                 continue

             if sym.type in [kconfiglib.BOOL, kconfiglib.TRISTATE]:
                 if sym.str_value == "y":
                     flags_lines.append('        "--@zephyr_kconfig//:%s=true",\n' % full_name)
             elif sym.type == kconfiglib.INT:
                 if sym.str_value:
                     try:
                         val = int(sym.str_value)
                         if val != 0:
                             flags_lines.append('        "--@zephyr_kconfig//:%s=%d",\n' % (full_name, val))
                     except ValueError:
                         pass
             elif sym.type == kconfiglib.HEX:
                 if sym.str_value:
                     try:
                         val = int(sym.str_value, 16)
                         if val != 0:
                             flags_lines.append('        "--@zephyr_kconfig//:%s=%d",\n' % (full_name, val))
                     except ValueError:
                         pass
             elif sym.type == kconfiglib.STRING:
                 if sym.str_value:
                     flags_lines.append('        "--@zephyr_kconfig//:%s=%s",\n' % (full_name, sym.str_value))

        flags_str = "".join(flags_lines)

        extra_constraints_by_variant = {
            "gcc": ["@bazel_tools//tools/cpp:gcc"],
            "llvm": ["@bazel_tools//tools/cpp:clang"],
        }
        variants = (
            [args.toolchain_variant]
            if args.toolchain_variant
            else ["gcc", "llvm"]
        )
        for variant in variants:
            constraints = [
                "@zephyr//constraints:zephyr_autoconf_force_included",
            ] + extra_constraints_by_variant.get(variant, [])
            f.write('platform(\n')
            f.write('    name = "zc_target_platform_%s",\n' % variant)
            f.write('    parents = ["%s"],\n' % args.parent_platform)
            f.write('    constraint_values = [\n')
            for c in constraints:
                f.write('        "%s",\n' % c)
            f.write('    ],\n')
            f.write('    flags = [\n')
            f.write(flags_str)
            f.write('        "--@zephyr//:autoconf_file=@zc_target//:zephyr/autoconf.h",\n')
            f.write('        "--@zephyr//:autoconf_dir=@zc_target//:autoconf_dir",\n')
            f.write('        "--@zephyr//:kconfig_config_file=@zc_target//:.config",\n')
            f.write('        "--@zephyr//:autoconf_library=@zc_target//:autoconf_library",\n')
            f.write('        "--@zephyr//:autoconf_symbols_to_link=@zc_target//:autoconf_symbols",\n')
            f.write('        "--@zephyr//:dts_cc_library=@zc_target//:devicetree_generated",\n')
            f.write('        "--@zephyr//:edt_pickle=@zc_target//:edt.pickle",\n')
            f.write('    ],\n')
            f.write(')\n\n')
            f.write('alias(\n')
            f.write('    name = "platform_%s",\n' % variant)
            f.write('    actual = ":zc_target_platform_%s",\n' % variant)
            f.write(')\n\n')

def _can_reuse_kconfig_dts(args, zephyr_base, board_dir, extra_roots=()):
    kconfig_dts_file = getattr(args, "kconfig_dts_file", None)
    if not (
        isinstance(kconfig_dts_file, (str, os.PathLike))
        and os.path.isfile(kconfig_dts_file)
    ):
        return False
    shared_bindings = set()
    for root in (
        [zephyr_base]
        + _list_attr(args, "modules")
        + _list_attr(args, "oot_dts_roots")
    ):
        for rel in ("zephyr/dts/bindings", "dts/bindings"):
            bdir = Path(root) / rel
            if bdir.exists():
                shared_bindings.add(bdir.resolve())
                break
    for extra_root in (getattr(args, "app_dir", None), board_dir, *extra_roots):
        if not isinstance(extra_root, (str, os.PathLike)) or not extra_root:
            continue
        for rel in ("zephyr/dts/bindings", "dts/bindings"):
            bdir = Path(extra_root) / rel
            if bdir.exists():
                if bdir.resolve() not in shared_bindings:
                    return False
                break
    return True


def run_kconfig_in_process(
    zephyr_base,
    kconfig_root,
    conf_files,
    config_out,
    autoconf_out,
    *,
    tracker,
    edt=None,
    forced_input_configs=False,
    conditional_hex_overrides=None,
):
    """Evaluates Kconfig in-process in a single pass with validation checks."""
    kconfig_dir = os.path.abspath(os.path.join(zephyr_base, "scripts", "kconfig"))
    if kconfig_dir not in sys.path:
        sys.path.insert(0, kconfig_dir)
    kconfig_py = os.path.join(kconfig_dir, "kconfig.py")
    tracker.add(kconfig_py)

    saved_edt_pickle = os.environ.pop("EDT_PICKLE", None) if edt is not None else None
    try:
        import kconfig
        import kconfigfunctions
        import kconfiglib
    finally:
        if saved_edt_pickle is not None:
            os.environ["EDT_PICKLE"] = saved_edt_pickle

    kconfigfunctions.doc_mode = os.environ.get("KCONFIG_DOC_MODE") == "1"
    try:
        if not kconfigfunctions.doc_mode:
            if edt is not None:
                kconfigfunctions.edt = edt
                kconfigfunctions.edtlib = inspect.getmodule(edt)
            else:
                edt_pickle = os.environ.get("EDT_PICKLE")
                if edt_pickle and os.path.isfile(edt_pickle):
                    with open(edt_pickle, "rb") as f:
                        kconfigfunctions.edt = pickle.load(f)
                        kconfigfunctions.edtlib = inspect.getmodule(
                            kconfigfunctions.edt
                        )
                else:
                    kconfigfunctions.edt = None
                    kconfigfunctions.edtlib = None

        with kconfig_utils.record_kconfig_sources(kconfiglib, tracker):
            kconf = kconfiglib.Kconfig(
                kconfig_root, warn_to_stderr=False, suppress_traceback=True
            )

        kconf.warn_assign_undef = True
        kconf.warn_assign_override = False
        kconf.warn_assign_redun = False

        if conf_files:
            kconf.load_config(conf_files[0])
            for config in conf_files[1:]:
                kconf.load_config(config, replace=False)

        if conditional_hex_overrides:
            for sym_name, int_val in conditional_hex_overrides.items():
                sym = kconf.syms.get(sym_name)
                if sym is not None and sym.visibility > 0:
                    sym.set_value(f"0x{int_val:x}")

        kconfig.check_no_promptless_assign(kconf)
        kconfig.check_assigned_sym_values(kconf)
        kconfig.check_assigned_choice_values(kconf)

        if kconf.syms.get("WARN_DEPRECATED", kconf.y).tri_value == 2:
            kconfig.check_deprecated(kconf)

        if kconf.syms.get("WARN_EXPERIMENTAL", kconf.y).tri_value == 2:
            kconfig.check_experimental(kconf)

        kconfig.check_not_secure(kconf)
        kconf.write_config(os.devnull)

        warn_only = r"warning:.*set more than once."

        if kconf.warnings:
            error_out = not forced_input_configs
            for warning in kconf.warnings:
                print("\n" + warning, file=sys.stderr)
                if not error_out and not re.search(warn_only, warning):
                    error_out = True
            if error_out:
                kconfig.err("Aborting due to Kconfig warnings")

        os.makedirs(os.path.dirname(os.path.abspath(config_out)), exist_ok=True)
        os.makedirs(
            os.path.dirname(os.path.abspath(autoconf_out)), exist_ok=True
        )
        kconf.write_config(config_out)
        kconf.write_autoconf(autoconf_out)

        for path in set(kconf.kconfig_filenames):
            tracker.add(os.path.realpath(os.path.join(kconf.srctree, path)))

        return kconf, kconfiglib
    finally:
        kconfigfunctions.edt = None
        kconfigfunctions.edtlib = None


def _filter_visible_hex_overrides(
    zephyr_base, kconfig_root, conf_files, conditional_hex_overrides, *, edt=None
):
    """Returns only overrides whose Kconfig symbol has visibility > 0."""
    if not conditional_hex_overrides or not os.path.isfile(kconfig_root):
        return {}
    kconfig_dir = os.path.abspath(os.path.join(zephyr_base, "scripts", "kconfig"))
    if kconfig_dir not in sys.path:
        sys.path.insert(0, kconfig_dir)
    saved_edt_pickle = os.environ.pop("EDT_PICKLE", None) if edt is not None else None
    try:
        import kconfigfunctions
        import kconfiglib
    finally:
        if saved_edt_pickle is not None:
            os.environ["EDT_PICKLE"] = saved_edt_pickle

    prev_edt = getattr(kconfigfunctions, "edt", None)
    prev_edtlib = getattr(kconfigfunctions, "edtlib", None)
    try:
        if edt is not None:
            kconfigfunctions.edt = edt
            kconfigfunctions.edtlib = inspect.getmodule(edt)
        kconf_probe = kconfiglib.Kconfig(
            kconfig_root, warn_to_stderr=False, suppress_traceback=True
        )
        if conf_files:
            kconf_probe.load_config(conf_files[0])
            for cfg in conf_files[1:]:
                kconf_probe.load_config(cfg, replace=False)
        visible = {}
        for sym_name, int_val in conditional_hex_overrides.items():
            sym = kconf_probe.syms.get(sym_name)
            if sym is not None and sym.visibility > 0:
                visible[sym_name] = int_val
        return visible
    finally:
        kconfigfunctions.edt = prev_edt
        kconfigfunctions.edtlib = prev_edtlib


def main():
    args = parse_args()

    zephyr_base = os.path.abspath(args.zephyr_base)
    output_dir = os.path.abspath(args.output_dir)
    board_dir = os.path.abspath(args.board_dir)

    tracker = kconfig_utils.InputRecorder()

    board_name = args.board.split("/")[0]
    tracker.add(os.path.join(board_dir, "board.yml"), os.path.join(board_dir, f"{board_name}.dts"))
    if not os.path.exists(os.path.join(board_dir, "board.yml")) and not os.path.exists(os.path.join(board_dir, f"{board_name}.dts")):
        found = False
        for root in [board_dir] + args.oot_dts_roots:
            if not os.path.isdir(root):
                tracker.add(root)
            for dirpath, dirs, filenames in kconfig_utils.filtered_walk(root, tracker=tracker):
                if os.path.basename(dirpath) == board_name or f"{board_name}.dts" in filenames or any(f.startswith(f"{board_name}_") and f.endswith(".dts") for f in filenames):
                    board_dir = os.path.abspath(dirpath)
                    found = True
                    break
            if found: break

    with tempfile.TemporaryDirectory() as tmp_dir:
        setup_environment(args, zephyr_base, tmp_dir, board_dir, tracker=tracker)

        generate_kconfig_aggregations(zephyr_base, args, tmp_dir, board_dir, tracker=tracker)

        for frag in args.conf_fragments:
            tracker.add(frag)

        resolved_shields, shield_dirs = discovery_utils.resolve_shields(
            _extract_shields(args),
            zephyr_base,
            _list_attr(args, "oot_dts_roots"),
            _list_attr(args, "modules"),
            tracker=tracker,
        )
        merged_dts_path, dts_roots = preprocess_dts(
            args,
            zephyr_base,
            tmp_dir,
            board_dir,
            tracker=tracker,
            rel_base_dir=output_dir,
            resolved_shields=resolved_shields,
            shield_dirs=shield_dirs,
        )
        edt = generate_edt_pickle(
            zephyr_base,
            output_dir,
            dts_roots,
            merged_dts_path,
            tracker=tracker,
        )
        generate_dts_headers(
            zephyr_base,
            output_dir,
            os.path.join(output_dir, "edt.pickle"),
            tracker=tracker,
            edt=edt,
        )
        if _can_reuse_kconfig_dts(
            args, zephyr_base, board_dir, extra_roots=dts_roots
        ):
            tracker.add(
                os.path.join(
                    zephyr_base,
                    "scripts",
                    "dts",
                    "gen_driver_kconfig_dts.py",
                )
            )
            shutil.copyfile(
                args.kconfig_dts_file, os.path.join(tmp_dir, "Kconfig.dts")
            )
        else:
            kconfig_utils.generate_kconfig_dts(
                zephyr_base,
                os.path.join(tmp_dir, "Kconfig.dts"),
                dts_roots,
                tracker=tracker,
            )

        conf_files = get_conf_files(
            args, board_dir, tracker=tracker, resolved_shields=resolved_shields
        )
        seen_real_confs = {os.path.realpath(c) for c in conf_files}
        for frag in args.conf_fragments:
            real_frag = os.path.realpath(frag)
            if real_frag not in seen_real_confs:
                conf_files.append(frag)
                seen_real_confs.add(real_frag)

        os.makedirs(os.path.join(output_dir, "zephyr"), exist_ok=True)

        raw_forced_fragments = getattr(args, "forced_conf_fragments", None)
        forced_fragments = (
            list(raw_forced_fragments)
            if isinstance(raw_forced_fragments, (list, tuple))
            else []
        )
        forced_conf_files = []
        for frag in forced_fragments:
            tracker.add(frag)
            if os.path.exists(frag) and frag not in forced_conf_files:
                forced_conf_files.append(frag)
        mcuboot_footer_out = {}
        sysbuild_forced_conf = generate_sysbuild_forced_config(
            zephyr_base,
            args,
            tmp_dir,
            board_dir,
            tracker=tracker,
            edt=edt,
            mcuboot_footer_out=mcuboot_footer_out,
        )
        if sysbuild_forced_conf:
            forced_conf_files.append(sysbuild_forced_conf)

        conditional_hex_overrides = {}
        if "rom_end_offset" in mcuboot_footer_out:
            conditional_hex_overrides["ROM_END_OFFSET"] = (
                mcuboot_footer_out["rom_end_offset"]
            )
        if "update_footer_size" in mcuboot_footer_out:
            conditional_hex_overrides["MCUBOOT_UPDATE_FOOTER_SIZE"] = (
                mcuboot_footer_out["update_footer_size"]
            )

        kconfig_root = os.path.join(zephyr_base, "Kconfig")
        app_kconfig = os.path.join(args.app_dir, "Kconfig")
        if os.path.exists(app_kconfig):
            kconfig_root = app_kconfig

        autoconf_out = os.path.join(output_dir, "zephyr", "autoconf.h")
        config_out = os.path.join(output_dir, ".config")
        kconfig_py = os.path.join(zephyr_base, "scripts", "kconfig", "kconfig.py")

        if not _is_mock(subprocess.run) and os.path.isfile(kconfig_py):
            kconf, kconfiglib = run_kconfig_in_process(
                zephyr_base,
                kconfig_root,
                conf_files + forced_conf_files,
                config_out,
                autoconf_out,
                tracker=tracker,
                edt=edt,
                forced_input_configs=bool(forced_conf_files),
                conditional_hex_overrides=conditional_hex_overrides,
            )
        else:
            if conditional_hex_overrides and sysbuild_forced_conf:
                visible_overrides = _filter_visible_hex_overrides(
                    zephyr_base,
                    kconfig_root,
                    conf_files + forced_conf_files,
                    conditional_hex_overrides,
                    edt=edt,
                )
                if visible_overrides:
                    with open(sysbuild_forced_conf, "a", encoding="utf-8") as f:
                        for sym_name, int_val in visible_overrides.items():
                            f.write(f"CONFIG_{sym_name}=0x{int_val:x}\n")
            env = os.environ.copy()
            tracker.add(kconfig_py)
            tmp_config_path = os.path.join(tmp_dir, ".config")
            kconfig_list_path = os.path.join(tmp_dir, "kconfig_list.txt")
            cmd = [
                sys.executable,
                "-B",
                "-s",
                kconfig_py,
                "--handwritten-input-configs",
            ]
            if forced_conf_files:
                cmd.append("--forced-input-configs")
            cmd.extend([
                kconfig_root,
                tmp_config_path,
                autoconf_out,
                kconfig_list_path,
            ] + conf_files + forced_conf_files)

            res = subprocess.run(cmd, env=env, capture_output=True, text=True)

            if res.stderr:
                print(res.stderr, file=sys.stderr)

            if res.returncode != 0:
                sys.exit(f"Kconfig generation failed with exit code {res.returncode}")

            if os.path.exists(tmp_config_path):
                shutil.copyfile(tmp_config_path, config_out)

            import kconfiglib
            # This parse sees the same environment as kconfig.py's, so its 'source'
            # globs and optional sources are the ones kconfig_list.txt doesn't show.
            with kconfig_utils.record_kconfig_sources(kconfiglib, tracker):
                kconf = kconfiglib.Kconfig(kconfig_root)
            kconf.load_config(config_out)
            tracker.add_kconfig_sources(kconfig_list_path)

        # Add the app name to autoconf.h
        with open(autoconf_out, "a") as f:
            f.write(f'#define APP_NAME "{args.app_name}"\n')

        min_sector_count = None
        if _is_enabled(kconf, "BOOT_MAX_IMG_SECTORS_AUTO"):
            min_sector_count = _compute_mcuboot_min_sectors(
                edt,
                single_slot=_is_enabled(kconf, "SINGLE_APPLICATION_SLOT")
                or _is_enabled(kconf, "SINGLE_APPLICATION_SLOT_RAM_LOAD"),
            )

        extra_autoconf_defines = [
            ("K_HEAP_MEM_POOL_SIZE", _get_k_heap_mem_pool_size(kconf)),
            ("ZVFS_EVENTFD_SIZE", _get_zvfs_eventfd_size(kconf)),
            ("ZVFS_OPEN_SIZE", _get_zvfs_open_size(kconf)),
            ("MIN_SECTOR_COUNT", min_sector_count),
        ]
        if any(val is not None for _, val in extra_autoconf_defines):
            with open(autoconf_out, "a") as f:
                for macro_name, macro_val in extra_autoconf_defines:
                    if macro_val is not None:
                        f.write(f"#define {macro_name} {macro_val}\n")

        generate_app_version_header(
            zephyr_base, args.app_dir, output_dir, tracker=tracker
        )
        generate_config_c(kconf, output_dir, args)
        generate_bazel_build(args, kconf, output_dir, kconfiglib)

        # Python code that ran: this script, its helpers, kconfiglib and
        # kconfigfunctions, and the devicetree modules loaded from edt.pickle.
        tracker.add_python_modules(
            os.path.join(zephyr_base, "scripts"),
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        )
        tracker.write(output_dir=output_dir, exclude_dirs=[tmp_dir])

if __name__ == "__main__":
    main()
