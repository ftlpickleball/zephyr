# SPDX-FileCopyrightText: Copyright 2026 The Pigweed Authors
# SPDX-License-Identifier: Apache-2.0

import os
from typing import NamedTuple


class ParsedBoardId(NamedTuple):
    board_name: str
    board_qualifiers: str
    board_revision: str


def parse_board_id(board_id: str) -> ParsedBoardId:
    """Splits a board_id string into ParsedBoardId(board_name, board_qualifiers, board_revision)."""
    # Isolate revision and its potential qualifiers from the board_name
    board_name, _, rev_and_qual = board_id.partition("@")
    board_revision, _, rev_qualifiers = rev_and_qual.partition("/")

    # Isolate qualifiers attached directly to board_name
    board_name, slash, name_qualifiers = board_name.partition("/")

    # Qualifiers from board_name overwrite qualifiers found in revision block
    board_qualifiers = name_qualifiers if slash else rev_qualifiers

    return ParsedBoardId(board_name, board_qualifiers, board_revision)


def get_app_board_override_candidates(
    board_name: str,
    board_qualifiers: str,
    board_revision: str,
    ext: str,
    sep: str = ".",
) -> list[str]:
    """Returns application boards/ override candidate filenames in precedence order.

    Order: base -> qualified -> revision -> qualified revision.
    """
    safe_q = board_qualifiers.lstrip("/").replace("/", "_")
    safe_rev = (board_revision or "").replace(".", "_")

    # Establish base prefixes (unqualified vs qualified)
    bases = [board_name]
    if safe_q:
        parts = board_qualifiers.lstrip("/").split("/")
        for i in range(len(parts)):
            q_sub = "_".join(parts[:i + 1])
            bases.append(f"{board_name}_{q_sub}")

    candidates = [f"{b}{sep}{ext}" for b in bases]

    # Extend the list, applying the Cartesian product of all suffixes to all the bases
    if safe_rev:
        suffixes = [f"_{safe_rev}"]
        if board_revision != safe_rev:
            suffixes.append(f"@{board_revision}")

        candidates.extend(f"{b}{s}{sep}{ext}" for b in bases for s in suffixes)

    return candidates


def _unique(paths):
    """Removes duplicates from 'paths', keeping the first occurrence."""
    return list(dict.fromkeys(paths))


def get_board_revision_defconfig_candidates(board_dir, board_name, board_qualifiers, board_revision):
    """Returns every revision defconfig/conf path probed in board_dir, existing or not.

    get_board_revision_defconfigs() returns the existing ones, in the same order.
    """
    if not (board_dir and board_revision):
        return []

    board_qualifiers = board_qualifiers.lstrip("/")
    safe_q = board_qualifiers.replace("/", "_") if board_qualifiers else ""
    safe_rev = board_revision.replace(".", "_") if board_revision else ""

    raw_candidates = [
        os.path.join(board_dir, "revisions", f"{safe_rev}_defconfig"),
        os.path.join(board_dir, "revisions", f"{board_revision}_defconfig"),
        os.path.join(board_dir, f"{board_name}_{safe_rev}_defconfig"),
        os.path.join(board_dir, "revisions", f"{safe_rev}.conf"),
        os.path.join(board_dir, "revisions", f"{board_revision}.conf"),
    ]
    if safe_q:
        raw_candidates.append(os.path.join(board_dir, f"{board_name}_{safe_q}_{safe_rev}_defconfig"))
    return _unique(raw_candidates)


def get_board_revision_defconfigs(board_dir, board_name, board_qualifiers, board_revision):
    """Returns existing revision defconfig/conf paths in board_dir."""
    return [
        cand
        for cand in get_board_revision_defconfig_candidates(board_dir, board_name, board_qualifiers, board_revision)
        if os.path.exists(cand)
    ]


def get_board_revision_overlay_candidates(board_dir, board_name, board_qualifiers, board_revision):
    """Returns every revision overlay path probed in board_dir, existing or not.

    get_board_revision_overlays() returns the existing ones, in the same order.
    """
    if not (board_dir and board_revision):
        return []

    board_qualifiers = board_qualifiers.lstrip("/")
    safe_q = board_qualifiers.replace("/", "_") if board_qualifiers else ""
    safe_rev = board_revision.replace(".", "_") if board_revision else ""

    raw_candidates = [
        os.path.join(board_dir, "revisions", f"{safe_rev}.overlay"),
        os.path.join(board_dir, "revisions", f"{board_revision}.overlay"),
        os.path.join(board_dir, f"{board_name}_{safe_rev}.overlay"),
    ]
    if safe_q:
        raw_candidates.append(os.path.join(board_dir, f"{board_name}_{safe_q}_{safe_rev}.overlay"))
    return _unique(raw_candidates)


def get_board_revision_overlays(board_dir, board_name, board_qualifiers, board_revision):
    """Returns existing revision overlay paths in board_dir."""
    return [
        cand
        for cand in get_board_revision_overlay_candidates(board_dir, board_name, board_qualifiers, board_revision)
        if os.path.exists(cand)
    ]


def check_filesystem_overrides(app_path, board_id):
    """Checks if application's boards/ directory has config or overlay overrides for board."""
    boards_dir = os.path.join(app_path, "boards")
    if not os.path.isdir(boards_dir):
        return False

    board_name, board_qualifiers, board_revision = parse_board_id(board_id)

    candidates = get_app_board_override_candidates(
        board_name, board_qualifiers, board_revision, "conf"
    ) + get_app_board_override_candidates(
        board_name, board_qualifiers, board_revision, "overlay"
    )

    for c in candidates:
        if os.path.exists(os.path.join(boards_dir, c)):
            return True
    return False


HW_ROOT_KEYS = ("arch_root", "board_root", "soc_root")


def module_hw_roots(module_root: str) -> dict[str, str]:
    """Absolute arch/board/soc roots a module declares in zephyr/module.yml build.settings.

    Mirrors CMake's zephyr_module.py: a module adds hardware only when it declares a root.
    """
    module_yml = os.path.join(module_root, "zephyr", "module.yml")
    if not os.path.exists(module_yml):
        return {}
    import yaml

    try:
        with open(module_yml, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except yaml.YAMLError:
        # Malformed module.yml declares nothing; scan_modules warns about it separately.
        return {}
    build = data.get("build") if isinstance(data, dict) else None
    settings = build.get("settings") if isinstance(build, dict) else None
    if not isinstance(settings, dict):
        return {}
    return {
        key: os.path.normpath(os.path.join(module_root, settings[key]))
        for key in HW_ROOT_KEYS
        if isinstance(settings.get(key), str)
    }


def extract_board_revisions(board_dict: dict) -> list[str]:
    """Extracts a list of revision raw names from board dictionary in board.yml.

    Supports three Zephyr HWM v2 schema formats in priority order:
      1. revision (dict) -> revisions (list)
      2. revision (list)
      3. revisions (list)
    """
    rev_sec = board_dict.get("revision")
    revs = []
    if isinstance(rev_sec, dict):
        revs = rev_sec.get("revisions", [])
    elif isinstance(rev_sec, list):
        revs = rev_sec
    elif isinstance(board_dict.get("revisions"), list):
        revs = board_dict.get("revisions")

    result = []
    if isinstance(revs, list):
        for rev in revs:
            rn_raw = rev.get("name") if isinstance(rev, dict) else str(rev)
            if rn_raw:
                result.append(rn_raw)
    return result


def get_default_board_revision(board_dir: str, board_name: str = "", tracker=None) -> str:
    """Returns the default revision declared in board.yml/board.yaml, or ''."""
    if not board_dir:
        return ""
    try:
        import yaml
    except ImportError:
        return ""

    for yml_name in ("board.yml", "board.yaml"):
        yml_path = os.path.join(board_dir, yml_name)
        if tracker is not None:
            tracker.add(yml_path)
        if not os.path.isfile(yml_path):
            continue
        try:
            with open(yml_path, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f)
        except Exception:
            return ""
        if not isinstance(data, dict):
            return ""
        entries = data.get("boards")
        if not isinstance(entries, list):
            board_obj = data.get("board", data)
            entries = [board_obj] if isinstance(board_obj, dict) else []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if board_name and entry.get("name") and entry.get("name") != board_name:
                continue
            rev_sec = entry.get("revision")
            if isinstance(rev_sec, dict) and rev_sec.get("default"):
                return str(rev_sec["default"])
        if isinstance(data.get("revision"), dict) and data["revision"].get("default"):
            return str(data["revision"]["default"])
        break
    return ""


def extract_module_board_root(module_dir: str, *, tracker=None) -> str | None:
    """Returns a module's board_root directory if declared in zephyr/module.yml."""
    if not module_dir or not os.path.isdir(module_dir):
        return None
    mod_yml = os.path.join(module_dir, "zephyr", "module.yml")
    if tracker is not None:
        tracker.add(mod_yml)
    if not os.path.isfile(mod_yml):
        return None
    try:
        import yaml

        with open(mod_yml, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    build_cfg = data.get("build")
    if not isinstance(build_cfg, dict):
        return None
    settings = build_cfg.get("settings")
    if not isinstance(settings, dict):
        return None
    board_root = settings.get("board_root")
    if not board_root:
        return None
    return os.path.normpath(os.path.join(os.path.abspath(module_dir), str(board_root)))


def get_shield_container_dirs(
    zephyr_base: str = "",
    oot_dts_roots=(),
    modules=(),
    *,
    include_zephyr_base: bool = True,
    tracker=None,
) -> list[str]:
    """Returns candidate `<board_root>/boards/shields` directories in precedence order."""
    zb_real = os.path.realpath(zephyr_base) if zephyr_base else ""
    zb_shields_real = (
        os.path.realpath(os.path.join(zephyr_base, "boards", "shields"))
        if zephyr_base
        else ""
    )

    raw_containers = []
    for root in oot_dts_roots or ():
        if not isinstance(root, (str, os.PathLike)) or not root:
            continue
        abs_r = os.path.abspath(str(root))
        raw_containers.append(os.path.join(abs_r, "boards", "shields"))
        if os.path.basename(abs_r.rstrip("/\\")) == "boards":
            raw_containers.append(os.path.join(abs_r, "shields"))

    for mod in modules or ():
        if not isinstance(mod, (str, os.PathLike)) or not mod:
            continue
        mod_board_root = extract_module_board_root(str(mod), tracker=tracker)
        if mod_board_root:
            raw_containers.append(os.path.join(mod_board_root, "boards", "shields"))

    if include_zephyr_base and zephyr_base:
        raw_containers.append(
            os.path.join(os.path.abspath(zephyr_base), "boards", "shields")
        )

    result = []
    seen_real = set()
    for c in raw_containers:
        real_c = os.path.realpath(c)
        if not include_zephyr_base and zb_real:
            if real_c == zb_shields_real or (real_c + os.sep).startswith(
                zb_real + os.sep
            ):
                continue
        if real_c not in seen_real:
            seen_real.add(real_c)
            result.append(c)
    return result


def discover_shields_in_dir(
    shields_dir: str, *, tracker=None
) -> tuple[dict[str, str], list[str], list[str]]:
    """Scans a `.../shields` directory matching scripts/list_shields.py.

    Returns (shield_to_dir, kconfig_shield_files, kconfig_defconfig_files).
    """
    shield_to_dir: dict[str, str] = {}
    kconfig_shields: list[str] = []
    kconfig_defconfigs: list[str] = []

    if not os.path.isdir(shields_dir):
        if tracker is not None:
            tracker.add(shields_dir)
        return shield_to_dir, kconfig_shields, kconfig_defconfigs

    if tracker is not None:
        tracker.add_dir(shields_dir)

    try:
        import yaml
    except ImportError:
        yaml = None

    for entry in sorted(os.listdir(shields_dir)):
        if entry.startswith(".") or entry == "__pycache__":
            continue
        maybe_shield = os.path.join(shields_dir, entry)
        if not os.path.isdir(maybe_shield):
            continue
        abs_shield_dir = os.path.abspath(maybe_shield)

        k_shield = os.path.join(abs_shield_dir, "Kconfig.shield")
        k_defconfig = os.path.join(abs_shield_dir, "Kconfig.defconfig")
        if tracker is not None:
            tracker.add(k_shield, k_defconfig)
        if os.path.isfile(k_shield):
            kconfig_shields.append(k_shield)
        if os.path.isfile(k_defconfig):
            kconfig_defconfigs.append(k_defconfig)

        yml_found = False
        for yml_name in ("shield.yml", "shield.yaml"):
            yml_path = os.path.join(abs_shield_dir, yml_name)
            if tracker is not None:
                tracker.add(yml_path)
            if not os.path.isfile(yml_path):
                continue
            yml_found = True
            if yaml is not None:
                try:
                    with open(yml_path, "r", encoding="utf-8") as f:
                        data = yaml.safe_load(f)
                except Exception:
                    data = None
                if isinstance(data, dict):
                    if isinstance(data.get("shields"), list):
                        for s_info in data["shields"]:
                            if isinstance(s_info, dict) and s_info.get("name"):
                                shield_to_dir.setdefault(
                                    str(s_info["name"]), abs_shield_dir
                                )
                    elif isinstance(data.get("shield"), dict) and data[
                        "shield"
                    ].get("name"):
                        shield_to_dir.setdefault(
                            str(data["shield"]["name"]), abs_shield_dir
                        )
            break

        if not yml_found and os.path.isfile(k_shield):
            if tracker is not None:
                tracker.add_dir(abs_shield_dir)
            for fname in sorted(os.listdir(abs_shield_dir)):
                if fname.endswith(".overlay"):
                    sname = fname[: -len(".overlay")]
                    shield_to_dir.setdefault(sname, abs_shield_dir)

    return shield_to_dir, kconfig_shields, kconfig_defconfigs


def discover_oot_shield_kconfigs(
    zephyr_base: str, oot_dts_roots=(), modules=(), *, tracker=None
) -> tuple[list[str], list[str]]:
    """Discovers out-of-tree Kconfig.shield and Kconfig.defconfig files."""
    kconfig_shields: list[str] = []
    kconfig_defconfigs: list[str] = []
    containers = get_shield_container_dirs(
        zephyr_base,
        oot_dts_roots,
        modules,
        include_zephyr_base=False,
        tracker=tracker,
    )
    for container in containers:
        _, ks, kd = discover_shields_in_dir(container, tracker=tracker)
        kconfig_shields.extend(ks)
        kconfig_defconfigs.extend(kd)
    return kconfig_shields, kconfig_defconfigs


def resolve_shields(
    shields: list[str],
    zephyr_base: str,
    oot_dts_roots=(),
    modules=(),
    *,
    tracker=None,
) -> tuple[list[tuple[str, str]], list[str]]:
    """Resolves shield names to `[(shield_name, shield_dir), ...]` and unique `shield_dirs`."""
    if not shields:
        return [], []

    shield_to_dir: dict[str, str] = {}
    zb_real = os.path.realpath(zephyr_base) if zephyr_base else ""
    containers = get_shield_container_dirs(
        zephyr_base,
        oot_dts_roots,
        modules,
        include_zephyr_base=True,
        tracker=tracker,
    )
    for container in containers:
        is_in_zephyr = bool(
            zb_real
            and (os.path.realpath(container) + os.sep).startswith(
                zb_real + os.sep
            )
        )
        # Avoid recording every unused upstream shield's metadata in @zc_*;
        # matched shield directories record their own metadata files below.
        sub_tracker = None if is_in_zephyr else tracker
        discovered, _, _ = discover_shields_in_dir(
            container, tracker=sub_tracker
        )
        for s_name, s_dir in discovered.items():
            shield_to_dir.setdefault(s_name, s_dir)

    missing = [s for s in shields if s not in shield_to_dir]
    if missing:
        available = ", ".join(sorted(shield_to_dir.keys())) or "(none)"
        raise RuntimeError(
            f"No shield named {missing!r} found. Available shields: {available}"
        )

    resolved: list[tuple[str, str]] = []
    shield_dirs: list[str] = []
    for s in shields:
        s_dir = shield_to_dir[s]
        resolved.append((s, s_dir))
        if s_dir not in shield_dirs:
            shield_dirs.append(s_dir)
            if tracker is not None:
                tracker.add(
                    os.path.join(s_dir, "shield.yml"),
                    os.path.join(s_dir, "shield.yaml"),
                    os.path.join(s_dir, "Kconfig.shield"),
                )
    return resolved, shield_dirs


def _get_shield_board_candidates(
    board_name: str,
    board_qualifiers: str,
    board_revision: str,
    ext: str,
) -> list[str]:
    """Returns shield board override filenames matching CMake zephyr_file(... SHORT)."""
    parts = [p for p in (board_qualifiers or "").lstrip("/").split("/") if p]
    if not parts:
        bases = [board_name]
    else:
        full_base = f"{board_name}_{'_'.join(parts)}"
        short_base = (
            f"{board_name}_{'_'.join(parts[1:])}"
            if len(parts) > 1
            else board_name
        )
        bases = _unique([full_base, short_base])
    cands = [f"{b}.{ext}" for b in bases]
    if board_revision:
        safe_rev = board_revision.replace(".", "_")
        suffixes = [f"_{safe_rev}"]
        if board_revision != safe_rev:
            suffixes.append(f"@{board_revision}")
        for sfx in suffixes:
            cands.extend(f"{b}{sfx}.{ext}" for b in bases)
    return _unique(cands)


def _get_shield_file_candidates(
    resolved_shields: list[tuple[str, str]],
    board_name: str,
    board_qualifiers: str,
    board_revision: str,
    ext: str,
) -> list[str]:
    """Returns candidate `.overlay` or `.conf` paths for resolved shields in CMake order."""
    if not resolved_shields:
        return []
    board_cands = _get_shield_board_candidates(
        board_name, board_qualifiers, board_revision, ext
    )
    candidates: list[str] = []
    for s_name, s_dir in resolved_shields:
        candidates.append(os.path.join(s_dir, f"{s_name}.{ext}"))
        for bc in board_cands:
            candidates.append(os.path.join(s_dir, "boards", bc))
        for bc in board_cands:
            candidates.append(os.path.join(s_dir, "boards", s_name, bc))
    return _unique(candidates)


def get_shield_overlays(
    resolved_shields: list[tuple[str, str]],
    board_name: str,
    board_qualifiers: str,
    board_revision: str = "",
    *,
    tracker=None,
) -> list[str]:
    """Returns existing shield `.overlay` files and records all probed candidates."""
    cands = _get_shield_file_candidates(
        resolved_shields, board_name, board_qualifiers, board_revision, "overlay"
    )
    if tracker is not None and cands:
        tracker.add(*cands)
    return [c for c in cands if os.path.exists(c)]


def get_shield_confs(
    resolved_shields: list[tuple[str, str]],
    board_name: str,
    board_qualifiers: str,
    board_revision: str = "",
    *,
    tracker=None,
) -> list[str]:
    """Returns existing shield `.conf` files and records all probed candidates."""
    cands = _get_shield_file_candidates(
        resolved_shields, board_name, board_qualifiers, board_revision, "conf"
    )
    if tracker is not None and cands:
        tracker.add(*cands)
    return [c for c in cands if os.path.exists(c)]
