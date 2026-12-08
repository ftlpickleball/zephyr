# SPDX-FileCopyrightText: Copyright 2025 The Pigweed Authors
# SPDX-License-Identifier: Apache-2.0

load("//bazel:naming.bzl", "derive_module_label", "find_package_boards", "get_app_hash", "get_zc_repo_name_from_precomputed", "normalize_app_label", "parse_label", "resolve_board_id", "sanitize_board_id")
load("//bazel/private:deps.bzl", "find_pin_files", "label_path", "new_tracker", "read_path_list", "readdir", "realpath_of", "repo_root", "watch_deps", "watch_pins", "watch_workspace_manifest", "workspace_relpath")
load("//bazel/private:repo_rule_python.bzl", "get_python")
load("//bazel/private:zephyr_kconfig_gen_symbols.bzl", "zephyr_kconfig_schema")
load("//bazel/private:zephyr_kconfig_gen_values.bzl", "gen_zephyr_config")
load("//bazel/private:zephyr_state.bzl", "zephyr_index_repo", "zephyr_state_repo")

# --- Helper Functions ---

def _parse_board_id(board_id):
    """Splits a board_id string into (board_name, qualifiers, board_rev)."""
    board_name, _, rev_and_qual = board_id.partition("@")
    board_rev, _, rev_qualifiers = rev_and_qual.partition("/")
    board_name, slash, name_qualifiers = board_name.partition("/")
    qualifiers = name_qualifiers if slash else rev_qualifiers
    return board_name, qualifiers, board_rev

def _get_override_candidates(board_name, qualifiers, board_rev, ext):
    """Returns application boards/ override candidate filenames in precedence order."""
    safe_q = qualifiers.lstrip("/").replace("/", "_")
    safe_rev = board_rev.replace(".", "_") if board_rev else ""

    bases = [board_name]
    if safe_q:
        parts = qualifiers.lstrip("/").split("/")
        for i in range(0, len(parts)):
            q_sub = "_".join(parts[:i + 1])
            bases.append("%s_%s" % (board_name, q_sub))

    candidates = ["%s.%s" % (b, ext) for b in bases]
    if safe_rev:
        suffixes = ["_%s" % safe_rev]
        if board_rev != safe_rev:
            suffixes.append("@%s" % board_rev)
        candidates.extend(["%s%s.%s" % (b, s, ext) for b in bases for s in suffixes])

    return candidates

def find_nearest_build_file(ctx, start_dir):
    """Finds the nearest directory containing a BUILD or BUILD.bazel file.

    Args:
        ctx: The module or repository context.
        start_dir: The directory to start the search from.

    Returns:
        The path to the nearest directory with a BUILD file, or None if not found.
    """
    current = start_dir

    # Limit search depth to avoid infinite loops
    for _ in range(15):
        if current.get_child("BUILD").exists or current.get_child("BUILD.bazel").exists:
            return current
        parent = current.dirname
        if parent == current:
            break
        current = parent
    return None

def find_module_root(mctx, start_dir, limit_dir = None):
    """Finds the nearest directory containing a MODULE.bazel file.

    Args:
        mctx: The module context.
        start_dir: The directory to start the search from.
        limit_dir: Optional directory to limit the search to (do not traverse above it).

    Returns:
        The path to the nearest directory with a MODULE.bazel file, or None if not found.
    """
    current = start_dir

    # Limit search depth to avoid infinite loops
    for _ in range(15):
        if not current:
            break
        if current.get_child("MODULE.bazel").exists:
            return current
        if limit_dir and current == limit_dir:
            break
        parent = current.dirname
        if not parent or parent == current:
            break
        current = parent
    return None

def get_dir_from_label(mctx, label, tracker):
    """Resolves a label to a directory path.

    If the label points to a file, it returns the directory containing that file.
    If the label points to a non-existent path (e.g., a rule target), it returns its parent.

    Args:
        mctx: The module or repository context.
        label: The label to resolve.
        tracker: The deps.bzl tracker, to resolve the label without watching it.

    Returns:
        A path object pointing to the directory.
    """
    path = label_path(tracker, label)
    if not path.exists:
        return path.dirname
    if path.is_dir:
        return path
    return path.dirname

def _dir_label_info(mctx, l, tracker, cache):
    """Returns what get_package_for_path() needs to know about one of its dir_labels."""
    key = str(l)
    if cache != None and key in cache:
        return cache[key]

    dir_path = get_dir_from_label(mctx, l, tracker)

    # Resolve repo root if external
    res_repo = ""
    if l.workspace_name:
        root = repo_root(tracker, l).realpath
        res_repo = str(l).split("//")[0]
    else:
        # Local repo (main workspace)
        root = tracker["ws_path"].realpath

    # The package is relative to the module root
    module_root = find_module_root(mctx, dir_path, limit_dir = root)
    if not module_root:
        module_root = root

    info = struct(
        dir_path_str = str(dir_path.realpath),
        res_repo = res_repo,
        module_root_str = str(module_root.realpath),
    )
    if cache != None:
        cache[key] = info
    return info

def _is_subpath(path_str, prefix_str):
    return path_str == prefix_str or path_str.startswith(prefix_str.rstrip("/") + "/")

def get_package_for_path(mctx, path, dir_labels, tracker, cache = None):
    """Resolves the Bazel package for a given absolute path.

    Args:
        mctx: The module context.
        path: The absolute path to resolve.
        dir_labels: A list of directory labels that might contain the path.
        tracker: The deps.bzl tracker, to resolve labels without watching them.
        cache: Optional dict to memoize per-label work across calls.

    Returns:
        The Bazel package string (e.g., '//arch/arm'), or None.
    """
    path_str = str(path.realpath)

    best_pkg = None
    best_len = -1
    best_dir_len = -1
    build_dir = None
    build_dir_str = None

    for l in dir_labels:
        info = _dir_label_info(mctx, l, tracker, cache)
        dir_path_str = info.dir_path_str

        if _is_subpath(path_str, dir_path_str):
            # Find the nearest BUILD file
            if build_dir_str == None:
                build_dir = find_nearest_build_file(mctx, path)
                build_dir_str = str(build_dir.realpath) if build_dir else ""
            if not build_dir_str:
                continue

            res_repo = info.res_repo
            label_workspace_root = info.module_root_str

            if _is_subpath(build_dir_str, label_workspace_root):
                pkg = build_dir_str[len(label_workspace_root):].strip("/")

                build_file = "BUILD.bazel"
                if build_dir.get_child("BUILD").exists:
                    build_file = "BUILD"
                full_pkg = (res_repo + "//" + pkg) if res_repo else ("@@//" + pkg)
                full_pkg = full_pkg + ":" + build_file

                # We want the longest match (most specific package)
                # AND we prefer more specific dir_labels
                is_better = False
                if best_pkg == None:
                    is_better = True
                elif len(dir_path_str) > best_dir_len:
                    is_better = True
                elif len(dir_path_str) == best_dir_len:
                    if len(build_dir_str) > best_len:
                        is_better = True
                    elif len(build_dir_str) == best_len and not res_repo and best_pkg.startswith("@"):
                        is_better = True

                if is_better:
                    best_len = len(build_dir_str)
                    best_dir_len = len(dir_path_str)
                    best_pkg = full_pkg

    return best_pkg

# --- Repository Rules ---

def _version_header_impl(ctx):
    """Implementation of version_header."""
    version_file = ctx.attr.version_file
    version_template = ctx.attr.version_template

    version_content = ctx.read(version_file)
    template_content = ctx.read(version_template)

    # Extract version components matching cmake/modules/version.cmake.
    version_major = 0
    version_minor = 0
    patchlevel = 0
    version_tweak = 0
    version_extra = ""
    for line in version_content.splitlines():
        if line.startswith("VERSION_MAJOR"):
            version_major = int(line.split("=", 1)[1].strip())
        elif line.startswith("VERSION_MINOR"):
            version_minor = int(line.split("=", 1)[1].strip())
        elif line.startswith("PATCHLEVEL"):
            patchlevel = int(line.split("=", 1)[1].strip())
        elif line.startswith("VERSION_TWEAK"):
            version_tweak = int(line.split("=", 1)[1].strip())
        elif line.startswith("EXTRAVERSION"):
            version_extra = line.split("=", 1)[1].strip()

    version_type = ctx.attr.VERSION_TYPE
    zephyr_version_code = (version_major << 16) | (version_minor << 8) | patchlevel
    version_num = (zephyr_version_code << 8) | version_tweak
    without_tweak = "{}.{}.{}".format(version_major, version_minor, patchlevel)
    with_tweak = "{}+{}".format(without_tweak, version_tweak)
    version_string = (
        "{}-{}".format(without_tweak, version_extra)
        if version_extra
        else without_tweak
    )
    version_tweak_string = with_tweak
    version_extended_string = "{}+{}".format(version_string, version_tweak)
    build_version_name = (
        "BUILD_VERSION"
        if version_type == "KERNEL"
        else version_type + "_BUILD_VERSION"
    )

    template_dict = {
        "VERSION_TYPE": version_type,
        "ZEPHYR_VERSION_CODE": str(zephyr_version_code),
        version_type + "VERSION": "0x%x" % version_num,
        version_type + "_VERSION_NUMBER": "0x%x" % zephyr_version_code,
        version_type + "_VERSION_MAJOR": str(version_major),
        version_type + "_VERSION_MINOR": str(version_minor),
        version_type + "_PATCHLEVEL": str(patchlevel),
        version_type + "_VERSION_TWEAK": str(version_tweak),
        version_type + "_VERSION_EXTRA": version_extra,
        version_type + "_VERSION_STRING": version_string,
        version_type + "_VERSION_EXTENDED_STRING": version_extended_string,
        version_type + "_VERSION_TWEAK_STRING": version_tweak_string,
        version_type + "_VERSION_CUSTOMIZATION": "",
        "BUILD_VERSION_NAME": build_version_name,
        build_version_name: "v" + version_string,
    }

    if version_type == "KERNEL":
        template_content = template_content.replace("#cmakedefine", "#define")
    else:
        lines = []
        for line in template_content.splitlines():
            if line.startswith("#cmakedefine "):
                macro_tok = line[len("#cmakedefine "):].split(" ", 1)[0].split("(", 1)[0]
                lines.append("/* #undef %s */" % macro_tok)
            else:
                lines.append(line)
        template_content = "\n".join(lines) + "\n"

    for variable, value in template_dict.items():
        template_content = template_content.replace("@" + variable + "@", value)

    ctx.file("zephyr/version.h", content = template_content, executable = False)
    ctx.file(
        "BUILD.bazel",
        content = """load("@rules_cc//cc:defs.bzl", "cc_library")

cc_library(
  name = "version",
  hdrs = ["zephyr/version.h"],
  includes = ["zephyr", "."],
  visibility = ["//visibility:public"],
)
""",
        executable = False,
    )

    return ctx.repo_metadata(reproducible = True)

version_header = repository_rule(
    implementation = _version_header_impl,
    attrs = {
        "version_file": attr.label(
            mandatory = True,
            allow_single_file = True,
        ),
        "version_template": attr.label(
            mandatory = True,
            allow_single_file = True,
        ),
        "VERSION_TYPE": attr.string(default = "KERNEL"),
    },
)

# --- Module Extensions ---

def _run_with_deps(mctx, python, name, script, args, deps_files, deps_dirs):
    """Runs a discovery script that supports --deps-out/--dirs-out and collects what it read."""
    deps_out = name + ".deps.txt"
    dirs_out = name + ".dirs.txt"
    deps_files.append(realpath_of(script))
    res = python.execute([str(script)] + args + ["--deps-out", deps_out, "--dirs-out", dirs_out])
    if res.return_code == 0:
        deps_files.extend(read_path_list(mctx, mctx.path(deps_out)) or [])
        deps_dirs.extend(read_path_list(mctx, mctx.path(dirs_out)) or [])
    return res

def _find_app_dirs(tracker, root, deps_files):
    """Returns the directories below `root` (inclusive) that contain a prj.conf.

    Equivalent to `find <root> -name out -prune -o -name 'bazel-*' -prune -o -name '.*' -prune
    -o -name prj.conf -print` (plus pruning `__pycache__`), in a deterministic order. Every
    directory visited is watched as a path (so creating or deleting it is noticed); adding an
    application anywhere below `root` re-runs the extension through `@skyframe_warmer//:done`
    (`root` in @zephyr) or `@zephyr_workspace_manifest//:done` (`root` in the main workspace).
    Symlinked directories are not followed.
    """
    if not root.is_dir:
        deps_files.append(realpath_of(root))
        return []
    found = []
    stack = [(root, str(root.realpath))]
    # Starlark does not support `while` loops; bound the DFS explicitly.
    for _ in range(1000000):
        if not stack:
            return found
        d, d_real = stack.pop()
        entries = sorted(readdir(tracker, d), key = _basename)
        has_prj_conf = False
        for e in entries:
            if e.basename == "prj.conf":
                has_prj_conf = True
                break
        if has_prj_conf:
            found.append(d)
        subdirs = []
        for e in entries:
            name = e.basename
            if name == "out" or name == "__pycache__" or name.startswith("bazel-") or name.startswith("."):
                continue
            if has_prj_conf and name == "sysbuild":
                # `<app>/sysbuild/<image>/prj.conf` holds sysbuild companion
                # Kconfig fragments (probed by parse_sysbuild_metadata.py), not
                # standalone top-level Zephyr applications.
                continue
            if e.is_dir:
                e_real = d_real + "/" + name
                if str(e.realpath) == e_real:
                    subdirs.append((e, e_real))
        stack.extend(reversed(subdirs))
    fail("_find_app_dirs exceeded directory traversal limit under %s" % root)

def _basename(p):
    return p.basename

def _zephyr_setup_core_impl(mctx):
    """Implementation of zephyr_setup_core module extension."""

    # Resolve external repository roots first so their anchor inputs come before main-workspace
    # inputs (avoiding extra Skyframe batches) and in-workspace overrides are known to
    # find_pin_files(). Fetched repositories are covered by watching workspace pin files; mutable
    # workspace files and directory listings (including in-workspace overrides) are watched at the
    # end via watch_deps().
    tracker = new_tracker(mctx, zephyr_manifest = "done")
    zephyr_root = repo_root(tracker, Label("//:BUILD.bazel"))
    python = get_python(
        mctx,
        extra_import_paths = [
            str(zephyr_root.get_child("scripts")),
            str(zephyr_root.get_child("bazel/tools/deps")),
        ],
        pip_deps = [
            Label("@zephyr_pip_deps//pyyaml"),
            Label("@zephyr_pip_deps//jsonschema"),
            Label("@zephyr_pip_deps//attrs"),
            Label("@zephyr_pip_deps//jsonschema_specifications"),
            Label("@zephyr_pip_deps//referencing"),
            Label("@zephyr_pip_deps//rpds_py"),
            Label("@zephyr_pip_deps//typing_extensions"),
        ],
    )
    apps_dir_labels = []
    boards_dir_labels = []
    modules_labels = []
    manual_boards = []
    global_shields = []
    pin_labels = []

    zephyr_ws = Label("//:BUILD.bazel").workspace_name
    for mod in mctx.modules:
        for tag in mod.tags.env:
            for app_lbl in tag.apps_dirs:
                if mod.is_root or app_lbl.workspace_name != zephyr_ws:
                    if app_lbl not in apps_dir_labels:
                        apps_dir_labels.append(app_lbl)
            if mod.is_root:
                pin_labels.extend(tag.pin_files)
            boards_dir_labels.extend(tag.boards_dirs)
            modules_labels.extend(tag.modules)
            manual_boards.extend(tag.manual_boards)
            for sh in tag.shields:
                if sh not in global_shields:
                    global_shields.append(sh)

    for l in modules_labels + boards_dir_labels + apps_dir_labels + pin_labels:
        repo_root(tracker, l)

    # New applications, boards and override files in the main-workspace directories named by the
    # tags above are noticed through this digest of their file names (module extensions cannot
    # watch directory trees, and per-directory DIRENTS inputs would each cost a Skyframe batch).
    watch_workspace_manifest(tracker)

    # Fetched repositories get no per-file watches. Their content can only change with their
    # definitions, which these files pin: MODULE.bazel (and those of in-workspace overrides), the
    # files they include, and the patches / BUILD overlays / lock files they reference.
    extra_pins = []
    for l in pin_labels:
        rel = workspace_relpath(tracker, realpath_of(label_path(tracker, l)))
        if rel == None:
            fail("zephyr_setup.env(pin_files) must be files in the main workspace: %s" % l)
        extra_pins.append(rel)
    override_relpaths = [workspace_relpath(tracker, r[:-1]) for r in tracker["local_roots"]]
    pin_files = find_pin_files(tracker, python, [""] + override_relpaths, extra_pins)
    watch_pins(tracker, pin_files)

    # Realpaths reported by the discovery scripts, watched at the end.
    deps_files = []
    deps_dirs = []

    # Discover Modules
    modules_dirs_map = {}
    for l in modules_labels:
        p = label_path(tracker, l)
        pkg_dir = label_path(tracker, l.same_package_label("BUILD.bazel")).dirname
        if p.basename == "module.yml" and p.dirname.basename == "zephyr":
            mod_root = p.dirname.dirname
        else:
            mod_root = pkg_dir

        modules_dirs_map[str(l)] = {
            "root": str(mod_root),
            "package_dir": str(pkg_dir),
        }

    scanner_script = label_path(tracker, Label("//bazel/tools/metadata:scan_modules.py"))

    # scan_modules.py imports module_hw_roots from here; track it so edits re-run discovery.
    label_path(tracker, Label("//bazel/tools/kconfig:discovery_utils.py"))
    scanner_res = _run_with_deps(mctx, python, "scan_modules", scanner_script, [
        "--modules-dirs-json",
        json.encode(modules_dirs_map),
    ], deps_files, deps_dirs)
    if scanner_res.return_code != 0:
        fail("scan_modules.py failed: %s" % scanner_res.stderr)
    discovered = json.decode(scanner_res.stdout)

    discovered_modules = {}  # name -> root
    module_hw_roots = {"arch_root": [], "board_root": [], "soc_root": []}  # declared in module.yml
    discovered_modules_labels = {}
    discovered_config_only_modules_labels = {}

    for item in discovered:
        name = item["name"]
        abs_path_str = item["abs_path"]
        dir_label_str = item["modules_dir_label"]
        relpath = item["relpath"]
        has_zephyr_module_target_in_build = item.get("has_zephyr_module_target_in_build", False)

        derived_label = derive_module_label(dir_label_str, relpath, name)
        discovered_modules[name] = abs_path_str
        for key, root in item.get("hw_roots", {}).items():
            module_hw_roots[key].append(root)
        module_info = {
            "target": derived_label,
            "original": dir_label_str,
            "relpath": relpath,
        }

        # Determine module linking mode:
        # Modules with a BUILD.bazel file containing a zephyr_module target
        # with a matching module name are Auto-Linked.
        # Otherwise, the module is Scan-Only (Kconfig/DTS only).
        auto_link = has_zephyr_module_target_in_build

        if auto_link:
            discovered_modules_labels[name] = module_info
        else:
            discovered_config_only_modules_labels[name] = module_info

    # Discover Boards
    list_boards_py = zephyr_root.get_child("scripts").get_child("list_boards.py")

    board_roots = [str(zephyr_root)]
    for l in boards_dir_labels:
        b_dir = get_dir_from_label(mctx, l, tracker)
        board_roots.append(str(b_dir))
    board_roots.extend(module_hw_roots["board_root"])

    # Modules add SoCs/arches only via module.yml build.settings, as zephyr_module.py does.
    soc_roots = [str(zephyr_root)] + module_hw_roots["soc_root"]
    arch_roots = [str(zephyr_root)] + module_hw_roots["arch_root"]
    cmd = [str(list_boards_py)]
    for r in arch_roots:
        cmd.extend(["--arch-root", r])
    for r in soc_roots:
        cmd.extend(["--soc-root", r])

    for r in board_roots:
        cmd.extend(["--board-root", r])
    cmd.extend(["--cmakeformat", "{NAME}:{DIR}:{QUALIFIERS}"])

    res = python.execute(cmd)
    if res.return_code != 0:
        fail("list_boards.py failed: %s" % res.stderr)

    # list_boards.py globs board.yml / soc.yml files below these roots: report what it read and
    # which directories it listed, so that new boards are noticed.
    hw_deps_script = label_path(tracker, Label("//bazel/tools/metadata:hardware_deps.py"))
    hw_args = ["--scripts-dir", str(zephyr_root.get_child("scripts"))]
    for r in board_roots:
        hw_args.extend(["--board-root", r])
    for r in soc_roots:
        hw_args.extend(["--soc-root", r])
    for r in arch_roots:
        hw_args.extend(["--arch-root", r])
    hw_res = _run_with_deps(mctx, python, "hardware", hw_deps_script, hw_args, deps_files, deps_dirs)
    if hw_res.return_code != 0:
        fail("hardware_deps.py failed: %s" % hw_res.stderr)

    zephyr_root_str = str(zephyr_root.realpath)
    zephyr_canonical = str(Label("//:BUILD.bazel")).split("//")[0]
    pkg_cache = {}
    board_index = {}
    package_to_boards = {}
    path_str_dict = {}

    for line in sorted(res.stdout.splitlines()):
        if not line:
            continue
        parts = line.split(":")
        if len(parts) < 2:
            continue

        name = parts[0]
        if name.startswith("NAME;"):
            name = name[5:]

        path_str = parts[1]
        if path_str.startswith("DIR;"):
            path_str = path_str[4:]
        path_str = path_str.split(";")[0]

        qualifiers = []
        if len(parts) >= 3:
            q_part = parts[2]
            if q_part.startswith("QUALIFIERS;"):
                q_part = q_part[11:]
            qualifiers = [q for q in q_part.split(";") if q]

        path = mctx.path(path_str)
        pkg_label = get_package_for_path(mctx, path, boards_dir_labels, tracker, pkg_cache)
        pkg_path = ""
        if not pkg_label:
            realpath_str = str(path.realpath)
            if realpath_str.startswith(zephyr_root_str):
                build_dir = find_nearest_build_file(mctx, path)
                if build_dir:
                    build_dir_str = str(build_dir.realpath)
                    rel_build_pkg = build_dir_str[len(zephyr_root_str):].strip("/")
                    build_file = "BUILD.bazel"
                    if build_dir.get_child("BUILD").exists:
                        build_file = "BUILD"
                    pkg_path = zephyr_canonical + "//" + rel_build_pkg
                    pkg_label = pkg_path + ":" + build_file
                else:
                    rel_path = realpath_str[len(zephyr_root_str):].strip("/")
                    build_file = "BUILD.bazel"
                    if path.get_child("BUILD").exists:
                        build_file = "BUILD"
                    pkg_path = zephyr_canonical + "//" + rel_path
                    pkg_label = pkg_path + ":" + build_file
            else:
                continue
        else:
            pkg_path = pkg_label.split(":")[0]

        board_index[name] = pkg_label

        if pkg_path not in package_to_boards:
            package_to_boards[pkg_path] = []
        if name not in package_to_boards[pkg_path]:
            package_to_boards[pkg_path].append(name)

        # Also register qualified names (board/soc)
        for q in qualifiers:
            full_board_id = name + "/" + q
            board_index[full_board_id] = pkg_label

            # Add to package_to_boards so it's discoverable
            if full_board_id not in package_to_boards[pkg_path]:
                package_to_boards[pkg_path].append(full_board_id)

        path_str_dict[path_str] = {
            "name": name,
            "qualifiers": qualifiers,
            "pkg_label": pkg_label,
            "pkg_path": pkg_path,
        }

    boards_json_file = "discovered_boards.json"
    board_revisions_file = "board_revisions.json"
    mctx.file(boards_json_file, json.encode(path_str_dict))

    board_meta_script = label_path(tracker, Label("//bazel/tools/metadata:parse_board_metadata.py"))
    board_meta_res = _run_with_deps(mctx, python, "board_metadata", board_meta_script, [
        "--boards-json",
        boards_json_file,
        "--output-json",
        board_revisions_file,
    ], deps_files, deps_dirs)
    if board_meta_res.return_code != 0:
        fail("parse_board_metadata.py failed (%d):\n%s" % (board_meta_res.return_code, board_meta_res.stderr))
    board_meta_data = json.decode(mctx.read(board_revisions_file))
    board_revisions_map = board_meta_data["board_revisions"]
    board_toolchains = board_meta_data["board_toolchains"]

    for path_str, bdata in path_str_dict.items():
        name = bdata["name"]
        qualifiers = bdata["qualifiers"]
        pkg_label = bdata["pkg_label"]
        pkg_path = bdata["pkg_path"]

        board_revisions = board_revisions_map.get(path_str, [])

        all_base_ids = [name]
        for q in qualifiers:
            all_base_ids.append(name + "/" + q)

        for rev in board_revisions:
            for base_id in all_base_ids:
                rev_board_id = base_id + "@" + rev
                board_index[rev_board_id] = pkg_label
                if rev_board_id not in package_to_boards[pkg_path]:
                    package_to_boards[pkg_path].append(rev_board_id)

    for mb in manual_boards:
        base, _, _ = mb.partition("@")
        base, _, _ = base.partition("/")
        if base and base in board_index:
            pkg_label = board_index[base]
            pkg_path = pkg_label.split(":", 1)[0]
            board_index[mb] = pkg_label
            if pkg_path in package_to_boards and mb not in package_to_boards[pkg_path]:
                package_to_boards[pkg_path].append(mb)

    # Discover Apps
    zephyr_packages_prefix = zephyr_canonical + "//"
    discovered_apps = {}
    discovered_apps_labels = {}
    oot_app_build_files = {}
    collision_registry = {}  # hash -> label

    for l in apps_dir_labels:
        if not str(l).startswith(zephyr_packages_prefix):
            oot_app_build_files[str(l)] = True
        dir_path = get_dir_from_label(mctx, l, tracker)
        for app_path in _find_app_dirs(tracker, dir_path, deps_files):
            app_pkg = get_package_for_path(mctx, app_path, apps_dir_labels, tracker, pkg_cache)
            if app_pkg:
                if not app_pkg.startswith(zephyr_packages_prefix):
                    oot_app_build_files[app_pkg] = True
                norm_app = normalize_app_label(app_pkg)

                build_dir = find_nearest_build_file(mctx, app_path)
                is_pkg_root = bool(build_dir and str(app_path.realpath) == str(build_dir.realpath))
                if norm_app in discovered_apps and not is_pkg_root:
                    continue
                app_dir_label = app_pkg
                if build_dir and not is_pkg_root:
                    rel_from_build = str(app_path.realpath)[len(str(build_dir.realpath)):].strip("/")
                    app_dir_label = str(app_pkg).split(":")[0] + ":" + rel_from_build + "/prj.conf"

                app_hash = get_app_hash(norm_app)

                collision_registry[app_hash] = norm_app
                discovered_apps[norm_app] = str(app_path)
                discovered_apps_labels[norm_app] = app_dir_label

    apps_json_file = "discovered_apps.json"
    test_metadata_file = "test_metadata.json"
    mctx.file(apps_json_file, json.encode(discovered_apps))

    # Parse metadata YAML
    script_path = label_path(tracker, Label("//bazel/tools/metadata:parse_test_metadata.py"))
    metadata_res = _run_with_deps(mctx, python, "test_metadata", script_path, [
        "--apps-json",
        apps_json_file,
        "--zephyr-root",
        str(zephyr_root),
        "--output-json",
        test_metadata_file,
    ], deps_files, deps_dirs)
    if metadata_res.return_code != 0:
        fail("parse_test_metadata.py failed (%d):\n%s" % (metadata_res.return_code, metadata_res.stderr))
    test_metadata_content = mctx.read(test_metadata_file)
    yaml_metadata = json.decode(test_metadata_content)

    sysbuild_metadata_file = "sysbuild_metadata.json"
    sysbuild_script_path = label_path(tracker, Label("//bazel/tools/metadata:parse_sysbuild_metadata.py"))
    sysbuild_res = _run_with_deps(mctx, python, "sysbuild_metadata", sysbuild_script_path, [
        "--apps-json",
        apps_json_file,
        "--output-json",
        sysbuild_metadata_file,
    ], deps_files, deps_dirs)
    if sysbuild_res.return_code != 0:
        fail("parse_sysbuild_metadata.py failed (%d):\n%s" % (sysbuild_res.return_code, sysbuild_res.stderr))
    sysbuild_metadata_content = mctx.read(sysbuild_metadata_file)
    sysbuild_metadata = json.decode(sysbuild_metadata_content)

    # board_index maps board IDs to package labels, not paths: in-tree boards are in Zephyr's own
    # repository, whose canonical name is zephyr_canonical ("@@" when Zephyr is the root module).
    zephyr_packages_prefix = zephyr_canonical + "//"

    default_sim_names = {
        "native_sim": True,
        "native_sim_64": True,
        "qemu_cortex_m3": True,
        "qemu_x86": True,
        "qemu_riscv32": True,
    }
    board_order = {}
    oot_board_set = {}
    manual_matched_set = {}
    default_sim_set = {}
    override_file_to_boards = {}

    for idx, (board_id, board_path) in enumerate(board_index.items()):
        board_order[board_id] = idx
        if not board_path.startswith(zephyr_packages_prefix):
            oot_board_set[board_id] = True

        has_rev = "@" in board_id
        board_base = board_id.split("/")[0]
        for mb in manual_boards:
            mb_has_rev = "@" in mb
            if has_rev != mb_has_rev:
                continue
            if has_rev:
                if board_id == mb:
                    manual_matched_set[board_id] = True
                    break
            elif board_id == mb or board_base == mb:
                manual_matched_set[board_id] = True
                break

        clean_b = board_base.split("@")[0]
        if clean_b in default_sim_names:
            default_sim_set[board_id] = True

        b_name, b_quals, b_rev = _parse_board_id(board_id)
        for ext in ("conf", "overlay", "sysbuild.yml"):
            for cand in _get_override_candidates(b_name, b_quals, b_rev, ext):
                override_file_to_boards.setdefault(cand, []).append(board_id)

    surviving_combinations = {}
    boards_fs_matched_cache = {}
    for app_pkg, app_path in discovered_apps.items():
        yaml_res = yaml_metadata.get(app_pkg, None)
        is_oot_app = not app_path.startswith(str(zephyr_root))
        has_yaml_boards = yaml_res != None and len(yaml_res) > 0

        # Entries of the app's boards/ directory, listed at most once per app_path when a board
        # reaches the filesystem check. Adding or removing an override re-runs the filter through
        # @skyframe_warmer//:done or @zephyr_workspace_manifest//:done (see _find_app_dirs()).
        needs_boards_listing = False
        if not has_yaml_boards:
            for b in board_index.keys():
                if is_oot_app and b in oot_board_set:
                    continue
                if b in manual_matched_set:
                    continue
                needs_boards_listing = True
                break

        fs_matched_boards = {}
        if needs_boards_listing:
            if app_path not in boards_fs_matched_cache:
                boards_dir = mctx.path(app_path).get_child("boards")
                app_fs_matched = {}
                if boards_dir.is_dir:
                    for e in readdir(tracker, boards_dir):
                        c = e.basename
                        if c in override_file_to_boards and boards_dir.get_child(c).exists:
                            for b in override_file_to_boards[c]:
                                app_fs_matched[b] = True
                else:
                    # Recorded as a (missing) path, so that creating the directory is noticed.
                    deps_files.append(realpath_of(boards_dir))
                boards_fs_matched_cache[app_path] = app_fs_matched
            fs_matched_boards = boards_fs_matched_cache[app_path]

        matched_boards = {}
        if is_oot_app:
            for b in oot_board_set.keys():
                matched_boards[b] = True
        for b in manual_matched_set.keys():
            matched_boards[b] = True
        if has_yaml_boards:
            for b in yaml_res:
                if b in board_index:
                    matched_boards[b] = True
        else:
            for b in fs_matched_boards.keys():
                matched_boards[b] = True
            if yaml_res == None:
                for b in default_sim_set.keys():
                    matched_boards[b] = True

        surviving_combinations[app_pkg] = sorted(matched_boards.keys(), key = board_order.get)

    # Resolve custom_repos board_ids against package_to_boards and surviving_combinations,
    # and normalize conf_fragments and dtc_overlays relative to workspace root.
    board_id_to_safe = {b: sanitize_board_id(b) for b in board_index.keys()}
    safe_to_board_id = {}
    for b, safe_b in board_id_to_safe.items():
        safe_to_board_id[safe_b] = b
        _, slash, variant = b.partition("/")
        if slash:
            safe_to_board_id.setdefault(sanitize_board_id(variant), b)

    resolved_custom_repos = []
    seen_custom_repo_names = {}
    for repo in sysbuild_metadata.get("custom_repos", []):
        parent_app = repo["parent_app"]
        parent_dir_lbl = discovered_apps_labels.get(parent_app, "")
        parent_repo = parent_dir_lbl.split("//", 1)[0] if "//" in parent_dir_lbl else "@@"
        raw_helper_label = repo["app_label"]
        qual_helper_label = (
            (parent_repo + raw_helper_label)
            if raw_helper_label.startswith("//")
            else raw_helper_label
        )
        helper_lbl = Label(qual_helper_label)
        helper_norm = normalize_app_label(helper_lbl)
        if helper_norm not in discovered_apps_labels:
            helper_dir = get_dir_from_label(mctx, helper_lbl, tracker)
            build_file = "BUILD" if helper_dir.get_child("BUILD").exists else "BUILD.bazel"
            helper_build_label = str(helper_lbl.same_package_label(build_file))
            discovered_apps_labels[helper_norm] = helper_build_label
            if not helper_build_label.startswith(zephyr_packages_prefix):
                oot_app_build_files[helper_build_label] = True
        resolved_conf_fragments = [
            f[2:].lstrip(":").replace(":", "/") if f.startswith("//") else ((parent_app + "/" + f) if not f.startswith("/") else f)
            for f in repo.get("conf_fragments", [])
        ]
        resolved_dtc_overlays = [
            ov[2:].lstrip(":").replace(":", "/") if ov.startswith("//") else ((parent_app + "/" + ov) if not ov.startswith("/") else ov)
            for ov in repo.get("dtc_overlays", [])
        ]

        plat = repo.get("platform")
        target_boards = []
        if plat:
            pkg, pkg_boards = find_package_boards(plat, package_to_boards)
            b_id = resolve_board_id(plat, pkg, pkg_boards, package_to_boards) if pkg_boards != None else None
            if not b_id:
                b_id = repo["board_id"] if repo["board_id"] in board_index else safe_to_board_id.get(sanitize_board_id(repo["board_id"]))
            if b_id:
                target_boards = [b_id]
        elif repo["board_id"] == "default_board":
            target_boards = surviving_combinations.get(parent_app, [])
        else:
            b_id = repo["board_id"] if repo["board_id"] in board_index else safe_to_board_id.get(sanitize_board_id(repo["board_id"]))
            if b_id:
                target_boards = [b_id]

        prefix = repo["name"][:12]
        for b_id in target_boards:
            safe_b = board_id_to_safe.get(b_id, sanitize_board_id(b_id))
            resolved_name = prefix + safe_b
            if resolved_name in seen_custom_repo_names:
                continue
            seen_custom_repo_names[resolved_name] = True
            resolved_repo = dict(repo)
            resolved_repo["name"] = resolved_name
            resolved_repo["app_label"] = qual_helper_label
            resolved_repo["board_id"] = b_id
            resolved_repo["conf_fragments"] = resolved_conf_fragments
            resolved_repo["dtc_overlays"] = resolved_dtc_overlays
            resolved_custom_repos.append(resolved_repo)

    sysbuild_metadata["custom_repos"] = resolved_custom_repos

    # Generate Repositories
    state_data = {
        "zephyr_root": "//:BUILD.bazel",
        "board_index": board_index,
        "apps": discovered_apps_labels,
        "modules": discovered_modules_labels,
        "config_only_modules": discovered_config_only_modules_labels,
        "oot_dts_roots": [str(l) for l in boards_dir_labels],
        "package_to_boards": package_to_boards,
        "manual_boards": manual_boards,
        "shields": global_shields,
        "board_toolchains": board_toolchains,
        "surviving_combinations": surviving_combinations,
        "sysbuild_metadata": sysbuild_metadata,
        "translated_conf": sysbuild_metadata.get("translated_confs", {}),
    }

    # What every configuration repository needs besides its own attributes. It is a separate file
    # so that discovering a new app or board (which changes state.json) does not re-run the
    # existing configurations. Modules are sorted by name within each group: the generators used
    # to read them from state.json, whose keys json.encode() sorts, and their order is visible in
    # the generated files.
    context = {
        "modules": [
            {"original": group[name]["original"], "relpath": group[name]["relpath"]}
            for group in [discovered_modules_labels, discovered_config_only_modules_labels]
            for name in sorted(group.keys())
        ],
        "oot_dts_roots": [str(l) for l in boards_dir_labels],
        "pin_files": pin_files,
    }
    context_json = json.encode(context)
    zephyr_state_repo(
        name = "zephyr_state",
        content = json.encode(state_data),
        context = context_json,
    )

    version_header(
        name = "zephyr_version",
        version_file = "//:VERSION",
        version_template = "//:version.h.in",
    )

    # Resolve canonical name prefix for this extension's repos
    repo_prefix = str(Label("//:BUILD.bazel")).split("//")[0] + "+zephyr_setup_apps+"

    repo_name_to_canonical = {}
    for app_pkg, boards in surviving_combinations.items():
        app_hash = get_app_hash(app_pkg)
        for board_id in boards:
            repo_name = get_zc_repo_name_from_precomputed(app_hash, board_id_to_safe[board_id])
            repo_name_to_canonical[repo_name] = repo_prefix + repo_name

    custom_repos = sysbuild_metadata.get("custom_repos", [])
    for repo in custom_repos:
        repo_name_to_canonical[repo["name"]] = repo_prefix + repo["name"]

    index_content = "PACKAGE_TO_BOARDS = %r\n" % package_to_boards
    index_content += "REPO_NAME_TO_CANONICAL = %r\n" % repo_name_to_canonical
    index_content += "SYSBUILD_METADATA = %r\n" % sysbuild_metadata
    safe_board_toolchains = {}
    for b in board_index.keys():
        b_name, b_quals, _ = _parse_board_id(b)
        base_b = b_name + ("/" + b_quals if b_quals else "")
        if base_b in board_toolchains:
            safe_board_toolchains[board_id_to_safe[b]] = board_toolchains[base_b]
        elif b_name in board_toolchains:
            safe_board_toolchains[board_id_to_safe[b]] = board_toolchains[b_name]
    index_content += "BOARD_TOOLCHAINS = %r\n" % safe_board_toolchains

    # The custom repos' fragment contents only matter to the configuration repositories, which
    # watch them. Whether they exist is reported by parse_sysbuild_metadata.py.
    sysbuild_custom_repos = {}
    for repo in custom_repos:
        safe_b = board_id_to_safe.get(repo["board_id"], sanitize_board_id(repo["board_id"]))
        key = "%s:%s:%s" % (repo["parent_app"], repo["helper_name"], safe_b)
        sysbuild_custom_repos[key] = repo["name"]

    index_content += "SYSBUILD_CUSTOM_REPOS = %r\n" % sysbuild_custom_repos

    local_modules = [
        discovered_modules_labels[name]["target"] + "._zephyr_module"
        for name in sorted(discovered_modules_labels.keys())
    ]

    zephyr_index_repo(
        name = "zephyr_index",
        content = index_content,
        local_modules = local_modules,
    )

    # WARNING: @zephyr_kconfig//:CONFIG_* flags are internal outputs populated by
    # per-(app, board) @zc_* platform(flags = ...) definitions during zephyr_transition.
    # NEVER pass --@zephyr_kconfig//:CONFIG_*=... on the Bazel CLI or in .bazelrc:
    # zephyr_transition intentionally omits the ~10,000 Kconfig flags from
    # transition(inputs = ...) to preserve Skyframe performance, so transitioned
    # zephyr_app targets take their Kconfig values exclusively from @zc_*'s evaluated
    # .config / autoconf.h (silently ignoring CLI --@zephyr_kconfig// overrides and
    # causing split-brain builds against autoconf.h). Always set Kconfig options via
    # prj.conf, boards/<board>.conf, or sysbuild fragments instead.
    #
    # The order the schema generator used to see these in, from state.json (sorted keys): board
    # packages by first appearance in board_index, and auto-linked modules by name.
    board_dirs = {board_index[b]: True for b in sorted(board_index.keys())}.keys()
    zephyr_kconfig_schema(
        name = "zephyr_kconfig",
        app_build_files = sorted(oot_app_build_files.keys()),
        board_dirs = board_dirs,
        context = context_json,
    )

    watch_deps(tracker, files = deps_files, dirs = deps_dirs)

    return mctx.extension_metadata(reproducible = True)

def _get_parent_platform(pkg, board_id):
    clean_board_id, _, _ = board_id.partition("@")
    board_family, slash, variant = clean_board_id.partition("/")
    target_name = variant.replace("/", "_") if slash else clean_board_id
    return pkg + ":" + target_name

def _lookup_board_toolchain(board_toolchains, board_id):
    b_name, b_quals, _ = _parse_board_id(board_id)
    base_b = b_name + ("/" + b_quals if b_quals else "")
    if base_b in board_toolchains:
        return board_toolchains[base_b]
    return board_toolchains.get(b_name, "")

def _zephyr_setup_apps_impl(mctx):
    """Implementation of zephyr_setup_apps module extension."""
    state_file = mctx.path(Label("@zephyr_state//:state.json"))
    if not state_file.exists:
        return mctx.extension_metadata(reproducible = True)
    state = json.decode(mctx.read(state_file))

    discovered_apps = state["apps"]
    board_index = state["board_index"]
    package_to_boards = state["package_to_boards"]

    # Reverse mapping for internal use to find the platform for a board
    board_to_package = {}
    for pkg, boards in package_to_boards.items():
        for b in boards:
            if b not in board_to_package:
                board_to_package[b] = pkg

    # Resolve canonical name prefix for this extension's repos
    repo_prefix = str(Label("//:BUILD.bazel")).split("//")[0] + "+zephyr_setup_apps+"

    # Declare ALL combinations
    all_repo_names = []
    repo_name_to_canonical = {}
    board_id_to_safe = {b: sanitize_board_id(b) for b in board_index.keys()}
    board_toolchains = state.get("board_toolchains", {})
    global_shields = state.get("shields", [])
    board_overlay_keys_cache = {}
    surviving_combinations = state["surviving_combinations"]
    for app_pkg, boards in surviving_combinations.items():
        app_hash = get_app_hash(app_pkg)
        for board_id in boards:
            repo_name = get_zc_repo_name_from_precomputed(app_hash, board_id_to_safe[board_id])
            pkg = board_to_package.get(board_id)
            if not pkg:
                continue

            parent_platform = _get_parent_platform(pkg, board_id)

            app_fragments = state.get("translated_conf", {}).get(app_pkg, {})
            main_fragment = app_fragments.get("main", "")
            raw_meta = state.get("sysbuild_metadata", {}).get("raw_metadata", {}).get(app_pkg, {})
            safe_b = board_id_to_safe[board_id]
            board_overlays_map = raw_meta.get("board_overlays", {})
            board_conf_frags_map = raw_meta.get("board_conf_fragments", {})
            board_shields_map = raw_meta.get("board_shields", {})
            dtc_overlays = list(raw_meta.get("overlays", []))
            conf_fragments = list(raw_meta.get("conf_fragments", []))
            if board_id not in board_overlay_keys_cache:
                board_name, qualifiers, board_rev = _parse_board_id(board_id)
                board_overlay_keys_cache[board_id] = [
                    c[:-len(".sysbuild.yml")]
                    for c in _get_override_candidates(board_name, qualifiers, board_rev, "sysbuild.yml")
                ] + [safe_b, board_id]
            overlay_keys = board_overlay_keys_cache[board_id]
            for k in overlay_keys:
                for ov in board_overlays_map.get(k, []):
                    if ov not in dtc_overlays:
                        dtc_overlays.append(ov)
                for cf in board_conf_frags_map.get(k, []):
                    if cf not in conf_fragments:
                        conf_fragments.append(cf)

            app_dir_label = discovered_apps.get(app_pkg, "")
            if app_dir_label.startswith("@") and not app_dir_label.startswith("@@//"):
                resolved_app_label = app_dir_label.split(":")[0] + ":" + app_pkg
            else:
                resolved_app_label = "//" + app_pkg if not app_pkg.startswith("//") else app_pkg

            is_bootloader_pkg = (
                "mcuboot" in app_dir_label.lower() and app_pkg.endswith("boot/zephyr")
            )
            shields = [] if is_bootloader_pkg else list(global_shields)
            for sh in raw_meta.get("shields", []):
                if sh not in shields:
                    shields.append(sh)
            for k in overlay_keys:
                for sh in board_shields_map.get(k, []):
                    if sh not in shields:
                        shields.append(sh)

            gen_zephyr_config(
                name = repo_name,
                app_label = resolved_app_label,
                app_dir = discovered_apps.get(app_pkg, ""),
                board_id = board_id,
                board_dir = board_index.get(board_id, ""),
                parent_platform = parent_platform,
                conf_fragments = conf_fragments,
                extra_kconfig = main_fragment,
                dtc_overlays = dtc_overlays,
                shields = shields,
                toolchain_variant = _lookup_board_toolchain(board_toolchains, board_id),
            )
            all_repo_names.append(repo_name)
            repo_name_to_canonical[repo_name] = repo_prefix + repo_name

    custom_repos = state.get("sysbuild_metadata", {}).get("custom_repos", [])
    for repo in custom_repos:
        board_id = repo["board_id"]
        pkg = board_to_package.get(board_id)
        if not pkg:
            continue

        parent_platform = _get_parent_platform(pkg, board_id)

        gen_zephyr_config(
            name = repo["name"],
            app_label = repo["app_label"],
            app_dir = discovered_apps.get(normalize_app_label(Label(repo["app_label"])), ""),
            sysbuild_app_dir = discovered_apps.get(repo.get("parent_app", ""), ""),
            board_id = board_id,
            board_dir = board_index.get(board_id, ""),
            parent_platform = parent_platform,
            conf_fragments = repo["conf_fragments"],
            dtc_overlays = repo.get("dtc_overlays", []),
            shields = repo.get("shields", []),
            extra_kconfig = repo.get("extra_kconfig", ""),
            helper_name = repo.get("helper_name", ""),
            toolchain_variant = _lookup_board_toolchain(board_toolchains, board_id),
        )
        all_repo_names.append(repo["name"])
        repo_name_to_canonical[repo["name"]] = repo_prefix + repo["name"]

    return mctx.extension_metadata(reproducible = True)

_env = tag_class(
    attrs = {
        "apps_dirs": attr.label_list(),
        "boards_dirs": attr.label_list(),
        "modules": attr.label_list(),
        "manual_boards": attr.string_list(),
        "shields": attr.string_list(),
        "pin_files": attr.label_list(
            doc = "Extra files in the main workspace that pin the content of fetched " +
                  "repositories (e.g. lock files read by other module extensions). Files " +
                  "referenced from MODULE.bazel and its includes are found automatically. " +
                  "Only honored for the root module.",
        ),
    },
)

zephyr_setup = module_extension(
    implementation = _zephyr_setup_core_impl,
    tag_classes = {
        "env": _env,
    },
)

zephyr_setup_apps = module_extension(
    implementation = _zephyr_setup_apps_impl,
)
