# SPDX-FileCopyrightText: Copyright 2026 The Pigweed Authors
# SPDX-License-Identifier: Apache-2.0

import unittest
import os
import shutil
import tempfile
from pathlib import Path
import sys
from unittest.mock import patch, MagicMock

# Import the script to test
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), ".")))
import kconfig_gen_values
import kconfig_utils


class _DummyDt:
    def __init__(self, filename, base_dir):
        self.filename = filename
        self._base_dir = base_dir


class _DummyBinding:
    def __init__(self, path, included_paths):
        self.path = path
        self._included_binding_paths = included_paths
        self.child_binding = None


class _DummyEdt:
    def __init__(self, dts_path, dt_filename, dt_base_dir, binding_path, included_paths):
        self.dts_path = dts_path
        self._dt = _DummyDt(dt_filename, dt_base_dir)
        self.bindings_dirs = []
        self._binding_paths = []
        self._binding_fname2path = {}
        self._compat2binding = {"vnd,foo": _DummyBinding(binding_path, included_paths)}
        self.nodes = []


class TestKconfigGenValues(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.zephyr_base = Path(self.test_dir) / "zephyr"
        self.zephyr_base.mkdir()

        # Create minimal Zephyr structure
        (self.zephyr_base / "scripts" / "kconfig").mkdir(parents=True)
        (self.zephyr_base / "arch" / "arm").mkdir(parents=True)
        (self.zephyr_base / "soc" / "nordic" / "nrf52").mkdir(parents=True)
        (self.zephyr_base / "boards" / "arm" / "nrf52840dk").mkdir(parents=True)
        (self.zephyr_base / "cmake" / "toolchain" / "zephyr").mkdir(parents=True)
        (self.zephyr_base / "cmake" / "toolchain" / "gnuarmemb").mkdir(parents=True)

        # Create some Kconfig files
        (self.zephyr_base / "Kconfig").write_text("mainmenu \"Test\"\n")

        # Mock kconfiglib and its wrapper
        self.kconfig_mock = MagicMock()
        sys.modules['kconfiglib'] = self.kconfig_mock
        self.kconfig_wrapper_mock = MagicMock()
        sys.modules['kconfig'] = self.kconfig_wrapper_mock

        # Mock pcpp
        self.pcpp_mock = MagicMock()
        self.pcpp_mock.__file__ = '/mock/pcpp/__init__.py'
        sys.modules['pcpp'] = self.pcpp_mock
        # A mock module is not a package: submodules must be mocked too.
        self.pcmd_mock = MagicMock()
        sys.modules['pcpp.pcmd'] = self.pcmd_mock

    def tearDown(self):
        shutil.rmtree(self.test_dir)

    def test_setup_environment(self):
        args = MagicMock()
        args.board = "nrf52840dk/nrf52840"
        args.toolchain_variant = None
        args.app_dir = os.path.join(self.test_dir, "app")
        output_dir = os.path.join(self.test_dir, "out")
        board_dir = os.path.join(self.test_dir, "board")

        kconfig_gen_values.setup_environment(args, str(self.zephyr_base), output_dir, board_dir)

        self.assertEqual(os.environ["BOARD"], "nrf52840dk")
        self.assertEqual(os.environ["BOARD_QUALIFIERS"], "nrf52840")
        self.assertEqual(os.environ["ARCH"], "*")
        self.assertEqual(os.environ["ZEPHYR_BASE"], str(self.zephyr_base))
        self.assertEqual(os.environ["APPLICATION_SOURCE_DIR"], os.path.abspath(args.app_dir))
        self.assertEqual(os.environ["KCONFIG_BOARD_DIR"], os.path.join(output_dir, "boards"))
        self.assertEqual(os.environ["TOOLCHAIN_KCONFIG_DIR"], os.path.join(str(self.zephyr_base), "cmake", "toolchain", "zephyr"))

    def test_setup_environment_native(self):
        args = MagicMock()
        args.board = "native_sim"
        args.toolchain_variant = None
        output_dir = os.path.join(self.test_dir, "out")
        board_dir = os.path.join(self.test_dir, "boards/native/native_sim")
        os.makedirs(output_dir, exist_ok=True)

        kconfig_gen_values.setup_environment(args, str(self.zephyr_base), output_dir, board_dir)
        self.assertEqual(os.environ["TOOLCHAIN_KCONFIG_DIR"], os.path.join(str(self.zephyr_base), "cmake", "toolchain", "host"))

    def test_setup_environment_explicit_toolchain(self):
        args = MagicMock()
        args.board = "nrf52840dk"
        args.toolchain_variant = "gnuarmemb"
        output_dir = os.path.join(self.test_dir, "out")
        board_dir = os.path.join(self.test_dir, "board")
        os.makedirs(output_dir, exist_ok=True)

        kconfig_gen_values.setup_environment(args, str(self.zephyr_base), output_dir, board_dir)
        self.assertEqual(os.environ["TOOLCHAIN_KCONFIG_DIR"], os.path.join(str(self.zephyr_base), "cmake", "toolchain", "gnuarmemb"))

    def test_setup_environment_bazel_platform_variants_resolve_to_zephyr_or_host(self):
        output_dir = os.path.join(self.test_dir, "out")
        os.makedirs(output_dir, exist_ok=True)

        for variant in ("gcc", "llvm"):
            args = MagicMock()
            args.board = "nrf52840dk/nrf52840"
            args.toolchain_variant = variant
            board_dir = os.path.join(self.test_dir, "board")
            kconfig_gen_values.setup_environment(args, str(self.zephyr_base), output_dir, board_dir)
            self.assertEqual(os.environ["ZEPHYR_TOOLCHAIN_VARIANT"], "zephyr")
            self.assertEqual(
                os.environ["TOOLCHAIN_KCONFIG_DIR"],
                os.path.join(str(self.zephyr_base), "cmake", "toolchain", "zephyr"),
            )

            args.board = "native_sim"
            board_dir = os.path.join(self.test_dir, "boards/native/native_sim")
            kconfig_gen_values.setup_environment(args, str(self.zephyr_base), output_dir, board_dir)
            self.assertEqual(os.environ["ZEPHYR_TOOLCHAIN_VARIANT"], "host")
            self.assertEqual(
                os.environ["TOOLCHAIN_KCONFIG_DIR"],
                os.path.join(str(self.zephyr_base), "cmake", "toolchain", "host"),
            )

    def test_setup_environment_default_board_revision(self):
        output_dir = os.path.join(self.test_dir, "out")
        board_dir = os.path.join(self.test_dir, "boards", "vendor", "target_board")
        os.makedirs(output_dir, exist_ok=True)
        os.makedirs(board_dir, exist_ok=True)
        board_yml = os.path.join(board_dir, "board.yml")
        with open(board_yml, "w", encoding="utf-8") as f:
            f.write(
                "boards:\n"
                "- name: target_board\n"
                "  revision:\n"
                "    format: custom\n"
                "    default: revC\n"
                "    revisions:\n"
                "      - name: revA\n"
                "      - name: revC\n"
            )

        args = MagicMock()
        args.board = "target_board/test_soc/cpu0"
        args.toolchain_variant = None
        args.app_dir = os.path.join(self.test_dir, "app")
        tracker = kconfig_utils.InputRecorder()

        kconfig_gen_values.setup_environment(
            args, str(self.zephyr_base), output_dir, board_dir, tracker=tracker
        )

        self.assertEqual(os.environ["BOARD"], "target_board")
        self.assertEqual(os.environ["BOARD_QUALIFIERS"], "test_soc/cpu0")
        self.assertEqual(os.environ["BOARD_REVISION"], "revC")
        self.assertIn(os.path.realpath(board_yml), tracker.files)

        explicit_tracker = kconfig_utils.InputRecorder()
        args.board = "target_board@revA/test_soc/cpu0"
        kconfig_gen_values.setup_environment(
            args,
            str(self.zephyr_base),
            output_dir,
            board_dir,
            tracker=explicit_tracker,
        )
        self.assertEqual(os.environ["BOARD_REVISION"], "revA")
        self.assertNotIn(os.path.realpath(board_yml), explicit_tracker.files)

    @patch('subprocess.run')
    def test_main_success(self, mock_run):
        output_dir = os.path.join(self.test_dir, "out")
        board_dir = str(self.zephyr_base / "boards" / "arm" / "nrf52840dk")

        # Mock subprocess.run for kconfig.py
        mock_res = MagicMock()
        mock_res.returncode = 0
        mock_res.stderr = ""
        mock_run.return_value = mock_res

        # Side effect to create dummy files that main() expects to read
        def create_files(*args, **kwargs):
             os.makedirs(os.path.join(output_dir, "zephyr"), exist_ok=True)
             with open(os.path.join(output_dir, ".config"), "w") as f:
                 f.write("CONFIG_FOO=y\n")
             with open(os.path.join(output_dir, "zephyr", "autoconf.h"), "w") as f:
                 f.write("#define CONFIG_FOO 1\n")
             return mock_res
        mock_run.side_effect = create_files

        # Mock kconfiglib
        mock_kconf = MagicMock()
        self.kconfig_mock.Kconfig.return_value = mock_kconf
        mock_kconf.unique_defined_syms = []

        with patch('sys.argv', [
            'kconfig_gen_values.py',
            '--zephyr-base', str(self.zephyr_base),
            '--app-dir', self.test_dir,
            '--board', 'nrf52840dk',
            '--board-dir', board_dir,
            '--parent-platform', '//platforms:test',
            '--output-dir', output_dir,
            '--app-name', 'my_custom_app'
        ]):
            # We need to mock other subprocess calls in main like generate_kconfig_dts
            with patch('kconfig_utils.generate_kconfig_dts'), \
                 patch('kconfig_gen_values.preprocess_dts') as mock_pre, \
                 patch('kconfig_gen_values.generate_edt_pickle'):
                mock_pre.return_value = ("merged.dts", [])
                kconfig_gen_values.main()
                self.assertEqual(mock_pre.call_args.kwargs.get("rel_base_dir"), os.path.abspath(output_dir))

        # Verify APP_NAME was added
        autoconf_path = os.path.join(output_dir, "zephyr", "autoconf.h")
        content = Path(autoconf_path).read_text()
        self.assertIn('#define APP_NAME "my_custom_app"', content)

        # Verify deps.txt and dep_dirs.txt were generated
        self.assertTrue(os.path.exists(os.path.join(output_dir, "deps.txt")))
        self.assertTrue(os.path.exists(os.path.join(output_dir, "dep_dirs.txt")))

    @patch('subprocess.run')
    def test_main_failure(self, mock_run):
        output_dir = os.path.join(self.test_dir, "out")
        board_dir = str(self.zephyr_base / "boards" / "arm" / "nrf52840dk")

        # Mock subprocess.run to fail
        mock_res = MagicMock()
        mock_res.returncode = 1
        mock_res.stderr = "Some Kconfig error"
        mock_run.return_value = mock_res

        with patch('sys.argv', [
            'kconfig_gen_values.py',
            '--zephyr-base', str(self.zephyr_base),
            '--app-dir', self.test_dir,
            '--board', 'nrf52840dk',
            '--board-dir', board_dir,
            '--parent-platform', '//platforms:test',
            '--output-dir', output_dir
        ]):
            with patch('kconfig_utils.generate_kconfig_dts'), \
                 patch('kconfig_gen_values.preprocess_dts') as mock_pre, \
                 patch('kconfig_gen_values.generate_edt_pickle'):
                mock_pre.return_value = ("merged.dts", [])

                with self.assertRaises(SystemExit) as cm:
                    kconfig_gen_values.main()

                self.assertEqual(str(cm.exception), "Kconfig generation failed with exit code 1")

    def test_get_conf_files_with_qualifiers(self):
        args = MagicMock()
        args.app_dir = self.test_dir
        board_dir = os.path.join(self.test_dir, "board")
        os.makedirs(board_dir, exist_ok=True)

        # Create a dummy defconfig file with underscores
        defconfig_path = os.path.join(board_dir, "harriet_evb2_mimxrt595s_cm33_defconfig")
        with open(defconfig_path, "w") as f:
            f.write("CONFIG_FOO=y\n")

        os.environ["BOARD"] = "harriet_evb2"
        os.environ["BOARD_QUALIFIERS"] = "mimxrt595s/cm33"

        conf_files = kconfig_gen_values.get_conf_files(args, board_dir, tracker=kconfig_utils.InputRecorder())

        self.assertIn(defconfig_path, conf_files)

    def test_get_conf_files_app_specific_with_nested_qualifier(self):
        args = MagicMock()
        args.app_dir = self.test_dir
        board_dir = os.path.join(self.test_dir, "board")
        os.makedirs(board_dir, exist_ok=True)

        # Create an app boards dir
        app_boards_dir = os.path.join(self.test_dir, "boards")
        os.makedirs(app_boards_dir, exist_ok=True)
        conf_path = os.path.join(app_boards_dir, "rpi_pico2_rp2350a_m33.conf")
        with open(conf_path, "w") as f:
             f.write("CONFIG_BAR=y\n")

        os.environ["BOARD"] = "rpi_pico2"
        os.environ["BOARD_QUALIFIERS"] = "rp2350a/m33"

        conf_files = kconfig_gen_values.get_conf_files(args, board_dir, tracker=kconfig_utils.InputRecorder())

        self.assertIn(conf_path, conf_files)

    def test_get_conf_files_with_revisions(self):
        args = MagicMock()
        args.app_dir = self.test_dir
        board_dir = os.path.join(self.test_dir, "board")
        os.makedirs(board_dir, exist_ok=True)

        app_boards_dir = os.path.join(self.test_dir, "boards")
        os.makedirs(app_boards_dir, exist_ok=True)

        board_defconfig = os.path.join(board_dir, "nrf52840dk_defconfig")
        with open(board_defconfig, "w") as f:
            f.write("CONFIG_BASE=y\n")

        rev_defconfig = os.path.join(board_dir, "nrf52840dk_1_0_0_defconfig")
        with open(rev_defconfig, "w") as f:
            f.write("CONFIG_REV=y\n")

        app_rev_conf = os.path.join(app_boards_dir, "nrf52840dk@1.0.0.conf")
        with open(app_rev_conf, "w") as f:
            f.write("CONFIG_APP_REV=y\n")

        os.environ["BOARD"] = "nrf52840dk"
        os.environ["BOARD_QUALIFIERS"] = "nrf52840"
        os.environ["BOARD_REVISION"] = "1.0.0"

        conf_files = kconfig_gen_values.get_conf_files(args, board_dir, tracker=kconfig_utils.InputRecorder())

        self.assertIn(board_defconfig, conf_files)
        self.assertIn(rev_defconfig, conf_files)
        self.assertIn(app_rev_conf, conf_files)
        # Verify order: base defconfig before revision defconfig, before app revision conf
        self.assertTrue(conf_files.index(board_defconfig) < conf_files.index(rev_defconfig))
        self.assertTrue(conf_files.index(rev_defconfig) < conf_files.index(app_rev_conf))

    def test_discover_overlays_none(self):
        app_dir = os.path.join(self.test_dir, "app")
        os.makedirs(app_dir, exist_ok=True)
        overlays = kconfig_gen_values.discover_overlays(app_dir, "board", "", tracker=kconfig_utils.InputRecorder())
        self.assertEqual(overlays, [])

    def test_discover_overlays_app_only(self):
        app_dir = os.path.join(self.test_dir, "app")
        os.makedirs(app_dir, exist_ok=True)
        app_overlay = os.path.join(app_dir, "app.overlay")
        Path(app_overlay).touch()

        overlays = kconfig_gen_values.discover_overlays(app_dir, "board", "", tracker=kconfig_utils.InputRecorder())
        self.assertEqual(overlays, [app_overlay])

    def test_discover_overlays_board_only(self):
        app_dir = os.path.join(self.test_dir, "app")
        boards_dir = os.path.join(app_dir, "boards")
        os.makedirs(boards_dir, exist_ok=True)
        board_overlay = os.path.join(boards_dir, "board.overlay")
        Path(board_overlay).touch()

        overlays = kconfig_gen_values.discover_overlays(app_dir, "board", "", tracker=kconfig_utils.InputRecorder())
        self.assertEqual(overlays, [board_overlay])

    def test_discover_overlays_qualified_board(self):
        app_dir = os.path.join(self.test_dir, "app")
        boards_dir = os.path.join(app_dir, "boards")
        os.makedirs(boards_dir, exist_ok=True)

        board_overlay = os.path.join(boards_dir, "board.overlay")
        soc_overlay = os.path.join(boards_dir, "board_soc.overlay")
        Path(board_overlay).touch()
        Path(soc_overlay).touch()

        overlays = kconfig_gen_values.discover_overlays(app_dir, "board", "/soc", tracker=kconfig_utils.InputRecorder())
        self.assertEqual(overlays, [board_overlay, soc_overlay])

    def test_discover_overlays_with_revisions(self):
        app_dir = os.path.join(self.test_dir, "app")
        boards_dir = os.path.join(app_dir, "boards")
        board_dir = os.path.join(self.test_dir, "board_dir")
        board_rev_dir = os.path.join(board_dir, "revisions")
        os.makedirs(boards_dir, exist_ok=True)
        os.makedirs(board_rev_dir, exist_ok=True)

        board_rev_overlay = os.path.join(board_rev_dir, "1.0.0.overlay")
        app_board_overlay = os.path.join(boards_dir, "board.overlay")
        app_rev_overlay = os.path.join(boards_dir, "board@1.0.0.overlay")
        app_overlay = os.path.join(app_dir, "app.overlay")

        Path(board_rev_overlay).touch()
        Path(app_board_overlay).touch()
        Path(app_rev_overlay).touch()
        Path(app_overlay).touch()

        overlays = kconfig_gen_values.discover_overlays(app_dir, "board", "soc", "1.0.0", board_dir, tracker=kconfig_utils.InputRecorder())
        self.assertEqual(overlays, [board_rev_overlay, app_board_overlay, app_rev_overlay])

    def test_discover_overlays_board_shadows_app_overlay(self):
        app_dir = os.path.join(self.test_dir, "app")
        boards_dir = os.path.join(app_dir, "boards")
        os.makedirs(boards_dir, exist_ok=True)

        app_overlay = os.path.join(app_dir, "app.overlay")
        board_overlay = os.path.join(boards_dir, "board.overlay")
        soc_overlay = os.path.join(boards_dir, "board_soc.overlay")

        Path(app_overlay).touch()
        Path(board_overlay).touch()
        Path(soc_overlay).touch()

        overlays = kconfig_gen_values.discover_overlays(app_dir, "board", "/soc", tracker=kconfig_utils.InputRecorder())
        self.assertEqual(overlays, [board_overlay, soc_overlay])

    def test_discover_overlays_board_app_overlay_precedence(self):
        app_dir = os.path.join(self.test_dir, "app")
        boards_dir = os.path.join(app_dir, "boards")
        board_dir = os.path.join(self.test_dir, "board_dir")
        board_rev_dir = os.path.join(board_dir, "revisions")
        os.makedirs(boards_dir, exist_ok=True)
        os.makedirs(board_rev_dir, exist_ok=True)

        board_rev_overlay = os.path.join(board_rev_dir, "1.0.0.overlay")
        board_app_overlay = os.path.join(board_dir, "mcuboot.overlay")
        app_board_overlay = os.path.join(boards_dir, "board.overlay")
        app_overlay = os.path.join(app_dir, "app.overlay")

        Path(board_rev_overlay).touch()
        Path(board_app_overlay).touch()
        Path(app_board_overlay).touch()
        Path(app_overlay).touch()

        tracker = kconfig_utils.InputRecorder()
        overlays = kconfig_gen_values.discover_overlays(
            app_dir, "board", "soc", "1.0.0", board_dir, "mcuboot", tracker=tracker
        )
        self.assertEqual(overlays, [board_rev_overlay, board_app_overlay, app_board_overlay])
        self.assertIn(os.path.realpath(board_app_overlay), tracker.files)

        # Even without app_board_overlay, board_app_overlay should shadow app.overlay
        os.remove(app_board_overlay)
        overlays_no_app_board = kconfig_gen_values.discover_overlays(
            app_dir, "board", "soc", "1.0.0", board_dir, "mcuboot", tracker=kconfig_utils.InputRecorder()
        )
        self.assertEqual(overlays_no_app_board, [board_rev_overlay, board_app_overlay])

    def test_get_conf_files_board_app_conf_precedence(self):
        args = MagicMock()
        args.app_dir = os.path.join(self.test_dir, "app")
        args.app_name = "mcuboot"
        board_dir = os.path.join(self.test_dir, "board_dir")
        app_boards_dir = os.path.join(args.app_dir, "boards")
        os.makedirs(board_dir, exist_ok=True)
        os.makedirs(app_boards_dir, exist_ok=True)

        prj_conf = os.path.join(args.app_dir, "prj.conf")
        board_app_conf = os.path.join(board_dir, "mcuboot.conf")
        app_board_conf = os.path.join(app_boards_dir, "nrf52840dk.conf")
        Path(prj_conf).touch()
        Path(board_app_conf).touch()
        Path(app_board_conf).touch()

        tracker = kconfig_utils.InputRecorder()
        with patch.dict(os.environ, {"BOARD": "nrf52840dk", "BOARD_QUALIFIERS": "", "BOARD_REVISION": ""}):
            conf_files = kconfig_gen_values.get_conf_files(args, board_dir, tracker=tracker)

        self.assertEqual(conf_files, [prj_conf, board_app_conf, app_board_conf])
        self.assertIn(os.path.realpath(board_app_conf), tracker.files)

    @patch('subprocess.run')
    def test_preprocess_dts_generates_input_c(self, mock_run):
        app_dir = os.path.join(self.test_dir, "app")
        board_dir = os.path.join(self.test_dir, "board")
        output_dir = os.path.join(self.test_dir, "out")
        os.makedirs(app_dir, exist_ok=True)
        os.makedirs(board_dir, exist_ok=True)
        os.makedirs(output_dir, exist_ok=True)

        base_dts = os.path.join(board_dir, "my_board.dts")
        Path(base_dts).touch()

        app_overlay = os.path.join(app_dir, "app.overlay")
        Path(app_overlay).touch()

        os.environ["BOARD"] = "my_board"
        os.environ["BOARD_QUALIFIERS"] = ""

        args = MagicMock()
        args.board = "my_board"
        args.app_dir = app_dir
        args.oot_dts_roots = []
        args.modules = []

        mock_run.return_value = MagicMock(returncode=0)

        abs_dts_path = os.path.join(self.test_dir, "some_included.dts")
        def fake_preprocessor(cmd_args):
            out_idx = cmd_args.index("-o") + 1
            out_path = cmd_args[out_idx]
            os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
            with open(out_path, "w") as f:
                f.write(f'#line 1 "{abs_dts_path}"\n/dts-v1/;\n#line 10 "rel_file.dtsi"\n')
            mock_cpp = MagicMock()
            mock_cpp.include_times = []
            mock_cpp.probed_includes = []
            return mock_cpp
        self.pcmd_mock.CmdPreprocessor.side_effect = fake_preprocessor

        merged_dts_path, dts_roots = kconfig_gen_values.preprocess_dts(
            args, str(self.zephyr_base), output_dir, board_dir, tracker=kconfig_utils.InputRecorder()
        )

        dts_input_path = os.path.join(output_dir, "dts_input.c")
        self.assertTrue(os.path.exists(dts_input_path))

        content = Path(dts_input_path).read_text()
        self.assertIn(f'#include "{os.path.relpath(base_dts, output_dir)}"', content)
        self.assertIn(f'#include "{os.path.relpath(app_overlay, output_dir)}"', content)
        self.assertNotIn(self.test_dir, content)

        # Verify zephyr.dts #line directives were relativized
        self.assertTrue(os.path.exists(merged_dts_path))
        dts_content = Path(merged_dts_path).read_text()
        rel_dts_path = os.path.relpath(abs_dts_path, output_dir)
        self.assertIn(f'#line 1 "{rel_dts_path}"', dts_content)
        self.assertIn('#line 10 "rel_file.dtsi"', dts_content)
        self.assertNotIn(self.test_dir, dts_content)

    @patch('subprocess.run')
    def test_preprocess_dts_rel_base_dir_with_tmp_dir(self, mock_run):
        app_dir = os.path.join(self.test_dir, "app")
        board_dir = os.path.join(self.test_dir, "board")
        tmp_dir = os.path.join(self.test_dir, "tmp_work")
        repo_out_dir = os.path.join(self.test_dir, "ob", "external", "zc_app")
        sibling_mod_dir = os.path.join(self.test_dir, "ob", "external", "hal_mod+")
        for d in (app_dir, board_dir, tmp_dir, repo_out_dir, os.path.join(sibling_mod_dir, "dts")):
            os.makedirs(d, exist_ok=True)

        base_dts = os.path.join(board_dir, "my_board.dts")
        Path(base_dts).touch()
        sibling_dtsi = os.path.join(sibling_mod_dir, "dts", "soc.dtsi")
        Path(sibling_dtsi).touch()

        os.environ["BOARD"] = "my_board"
        os.environ["BOARD_QUALIFIERS"] = ""

        args = MagicMock()
        args.board = "my_board"
        args.app_dir = app_dir
        args.oot_dts_roots = []
        args.modules = [sibling_mod_dir]

        def fake_preprocessor(cmd_args):
            out_idx = cmd_args.index("-o") + 1
            out_path = cmd_args[out_idx]
            with open(out_path, "w") as f:
                f.write(f'#line 1 "{sibling_dtsi}"\n/dts-v1/;\n')
            mock_cpp = MagicMock()
            mock_cpp.include_times = []
            mock_cpp.probed_includes = []
            return mock_cpp
        self.pcmd_mock.CmdPreprocessor.side_effect = fake_preprocessor

        merged_dts_path, _ = kconfig_gen_values.preprocess_dts(
            args,
            str(self.zephyr_base),
            tmp_dir,
            board_dir,
            tracker=kconfig_utils.InputRecorder(),
            rel_base_dir=repo_out_dir,
        )

        dts_content = Path(merged_dts_path).read_text()
        expected_rel = os.path.join("..", "hal_mod+", "dts", "soc.dtsi")
        self.assertIn(f'#line 1 "{expected_rel}"', dts_content)
        self.assertNotIn(self.test_dir, dts_content)

    def test_normalize_edt_pickle_cleans_base_dir_and_included_bindings(self):
        checkout = os.path.join(self.test_dir, "checkout")
        output_dir = os.path.join(self.test_dir, "ob", "external", "zc_app")
        os.makedirs(checkout, exist_ok=True)
        os.makedirs(output_dir, exist_ok=True)
        Path(os.path.join(checkout, "MODULE.bazel")).touch()

        binding_file = os.path.join(checkout, "dts", "bindings", "foo.yaml")
        included_file = os.path.join(checkout, "dts", "bindings", "base.yaml")
        pickle_path = os.path.join(output_dir, "edt.pickle")

        import pickle
        edt = _DummyEdt(
            dts_path=os.path.join(self.test_dir, "tmp", "zephyr.dts"),
            dt_filename=os.path.join(self.test_dir, "tmp", "zephyr.dts"),
            dt_base_dir=os.path.join(self.test_dir, "tmp"),
            binding_path=binding_file,
            included_paths={included_file},
        )
        with open(pickle_path, "wb") as f:
            pickle.dump(edt, f, protocol=4)

        kconfig_gen_values._normalize_edt_pickle(pickle_path, str(self.zephyr_base), output_dir)

        with open(pickle_path, "rb") as f:
            cleaned = pickle.load(f)
        self.assertEqual(cleaned.dts_path, "zephyr.dts")
        self.assertEqual(cleaned._dt.filename, "zephyr.dts")
        self.assertEqual(cleaned._dt._base_dir, ".")
        self.assertEqual(cleaned._compat2binding["vnd,foo"].path, os.path.join("dts", "bindings", "foo.yaml"))
        self.assertEqual(
            cleaned._compat2binding["vnd,foo"]._included_binding_paths,
            {os.path.join("dts", "bindings", "base.yaml")},
        )

    @patch('subprocess.run')
    def test_generate_dts_headers(self, mock_run):
        output_dir = os.path.join(self.test_dir, "out")
        edt_pickle_path = os.path.join(output_dir, "edt.pickle")

        kconfig_gen_values.generate_dts_headers(
            str(self.zephyr_base), output_dir, edt_pickle_path, tracker=kconfig_utils.InputRecorder()
        )

        mock_run.assert_called_once()
        args, kwargs = mock_run.call_args
        cmd = args[0]
        self.assertIn(os.path.join(str(self.zephyr_base), "scripts", "dts", "gen_defines.py"), cmd)
        self.assertIn("--edt-pickle", cmd)
        self.assertIn(os.path.relpath(edt_pickle_path, output_dir), cmd)
        self.assertIn("--header-out", cmd)
        self.assertIn(os.path.relpath(os.path.join(output_dir, "zephyr", "devicetree_generated.h"), output_dir), cmd)
        self.assertEqual(kwargs.get("cwd"), output_dir)

    def test_setup_environment_with_bzlmod_modules(self):
        args = MagicMock()
        args.board = "nrf52840dk"
        args.toolchain_variant = None
        # Bzlmod canonical name format for injected repos
        module_dir = os.path.join(self.test_dir, "external", "+_repo_rules+hal_nordic")
        os.makedirs(module_dir, exist_ok=True)
        args.modules = [module_dir]

        output_dir = os.path.join(self.test_dir, "out")
        board_dir = os.path.join(self.test_dir, "board")

        kconfig_gen_values.setup_environment(args, str(self.zephyr_base), output_dir, board_dir)

        # Verify ZEPHYR_<MODULE>_MODULE_DIR is set correctly
        # 'hal_nordic+...' -> 'HAL_NORDIC'
        self.assertEqual(os.environ["ZEPHYR_HAL_NORDIC_MODULE_DIR"], os.path.abspath(module_dir))

        # Check if it was written to the env file
        kconfig_env_file = os.path.join(output_dir, "kconfig_module_dirs.env")
        self.assertTrue(os.path.exists(kconfig_env_file))
        content = Path(kconfig_env_file).read_text()
        self.assertIn(f"ZEPHYR_HAL_NORDIC_MODULE_DIR={os.path.abspath(module_dir)}", content)

    def test_setup_environment_with_bazel_module_repo(self):
        args = MagicMock()
        args.board = "nrf52840dk"
        args.toolchain_variant = None
        # A bazel_dep module's repo is named "<module>+".
        module_dir = os.path.join(self.test_dir, "external", "hal_nordic+")
        os.makedirs(module_dir, exist_ok=True)
        args.modules = [module_dir]

        output_dir = os.path.join(self.test_dir, "out")
        board_dir = os.path.join(self.test_dir, "board")

        kconfig_gen_values.setup_environment(args, str(self.zephyr_base), output_dir, board_dir)

        self.assertEqual(os.environ["ZEPHYR_HAL_NORDIC_MODULE_DIR"], os.path.abspath(module_dir))

    def test_generate_kconfig_aggregations_with_modules(self):
        output_dir = os.path.join(self.test_dir, "out")
        board_dir = os.path.join(self.test_dir, "board")

        # Create soc.yml in Zephyr to ensure it is discovered
        (self.zephyr_base / "soc" / "nordic" / "nrf52" / "soc.yml").touch()

        # Create an OOT module with soc.yml that declares soc_root, as CMake requires.
        module_dir = os.path.join(self.test_dir, "my_module")
        (Path(module_dir) / "soc" / "my_soc").mkdir(parents=True)
        (Path(module_dir) / "soc" / "my_soc" / "soc.yml").touch()
        (Path(module_dir) / "soc" / "my_soc" / "Kconfig.defconfig").write_text("config SOC_MY_SOC\n")
        (Path(module_dir) / "soc" / "my_soc" / "Kconfig").write_text("config SOC_MY_SOC\n")
        (Path(module_dir) / "zephyr").mkdir()
        (Path(module_dir) / "zephyr" / "module.yml").write_text("build:\n  settings:\n    soc_root: .\n")

        # A module with a soc/ dir but no soc_root setting must not contribute SoCs.
        silent_dir = os.path.join(self.test_dir, "silent_module")
        (Path(silent_dir) / "soc" / "other").mkdir(parents=True)
        (Path(silent_dir) / "soc" / "other" / "soc.yml").touch()
        (Path(silent_dir) / "zephyr").mkdir()
        (Path(silent_dir) / "zephyr" / "module.yml").write_text("build:\n  kconfig: Kconfig\n")

        args = MagicMock()
        args.modules = [module_dir, silent_dir]

        tracker = kconfig_utils.InputRecorder()
        os.environ["BOARD"] = "nrf52840dk"
        with patch('kconfig_utils.generate_aggregation_file') as mock_gen:
            kconfig_gen_values.generate_kconfig_aggregations(str(self.zephyr_base), args, output_dir, board_dir, tracker=tracker)

            # Verify that generate_aggregation_file was called with the OOT soc directory
            mock_gen.assert_any_call(
                os.path.join(output_dir, "soc", "Kconfig.defconfig"),
                [os.path.join(str(self.zephyr_base), "soc/nordic/nrf52"), os.path.join(module_dir, "soc/my_soc")],
                "SoC defconfigs",
                tracker=tracker,
            )
            mock_gen.assert_any_call(
                os.path.join(output_dir, "boards", "Kconfig.nrf52840dk"),
                [board_dir],
                "Board v2 Kconfigs",
                tracker=tracker,
            )

    @patch('subprocess.run')
    def test_preprocess_dts_deduplicates_roots(self, mock_run):
        app_dir = os.path.join(self.test_dir, "app")
        board_dir = os.path.join(self.test_dir, "board")
        output_dir = os.path.join(self.test_dir, "out")
        os.makedirs(app_dir, exist_ok=True)
        os.makedirs(board_dir, exist_ok=True)
        os.makedirs(output_dir, exist_ok=True)

        base_dts = os.path.join(board_dir, "my_board.dts")
        Path(base_dts).touch()

        os.environ["BOARD"] = "my_board"
        os.environ["BOARD_QUALIFIERS"] = ""

        args = MagicMock()
        args.board = "my_board"
        args.app_dir = app_dir
        # Duplicate roots
        args.oot_dts_roots = [self.test_dir, self.test_dir]
        args.modules = []

        mock_run.return_value = MagicMock(returncode=0)

        with patch('kconfig_gen_values.discover_overlays') as mock_overlays:
            mock_overlays.return_value = []
            merged_dts_path, dts_roots = kconfig_gen_values.preprocess_dts(
                args, str(self.zephyr_base), output_dir, board_dir, tracker=kconfig_utils.InputRecorder()
            )

        # Verify dts_roots includes app_dir and board_dir and has no duplicates
        self.assertIn(Path(app_dir), dts_roots)
        self.assertIn(Path(board_dir), dts_roots)
        self.assertEqual(dts_roots.count(Path(self.test_dir)), 1)
        pcpp_args = self.pcmd_mock.CmdPreprocessor.call_args[0][0]
        self.assertIn("-D__DTS__=1", pcpp_args)

    @patch('subprocess.run')
    def test_generate_edt_pickle_resolves_and_deduplicates_bindings(self, mock_run):
        output_dir = os.path.join(self.test_dir, "out")
        os.makedirs(output_dir, exist_ok=True)

        # Create two paths that resolve to the same absolute path (via symlink or relative)
        dir1 = os.path.join(self.test_dir, "dir1")
        os.makedirs(os.path.join(dir1, "dts", "bindings"))

        # Relative path to dir1
        dir2 = os.path.join(self.test_dir, "out", "..", "dir1")

        dts_roots = [Path(dir1), Path(dir2)]

        kconfig_gen_values.generate_edt_pickle(
            str(self.zephyr_base), output_dir, dts_roots, "merged.dts", tracker=kconfig_utils.InputRecorder()
        )

        mock_run.assert_called_once()
        args, kwargs = mock_run.call_args
        cmd = args[0]

        # Count occurrences of bindings dir in arguments
        rel_bdir = os.path.relpath(str(Path(dir1).resolve() / "dts" / "bindings"), output_dir)
        bindings_args = [a for a in cmd if a == rel_bdir]
        # Should be deduplicated and relative to output_dir
        self.assertEqual(len(bindings_args), 1)
        self.assertFalse(os.path.isabs(rel_bdir))
        self.assertEqual(kwargs.get("cwd"), output_dir)

    @patch('subprocess.run')
    def test_main_writes_deps(self, mock_run):
        output_dir = os.path.join(self.test_dir, "out")
        app_dir = os.path.join(self.test_dir, "app")
        os.makedirs(app_dir)
        app_kconfig = os.path.join(app_dir, "Kconfig")
        Path(app_kconfig).write_text('source "Kconfig.zephyr"\n')
        board_dir = self.zephyr_base / "boards" / "arm" / "nrf52840dk"
        (board_dir / "board.yml").write_text("board:\n  name: nrf52840dk\n")
        (self.zephyr_base / "soc" / "nordic" / "nrf52" / "soc.yml").touch()
        zephyr_kconfig = str(self.zephyr_base / "Kconfig")

        def run_kconfig(cmd, **kwargs):
            if "--handwritten-input-configs" in cmd:
                idx = cmd.index("--handwritten-input-configs")
                config_out = cmd[idx + 2]
                autoconf_out = cmd[idx + 3]
                kconfig_list_out = cmd[idx + 4]
                os.makedirs(os.path.dirname(autoconf_out), exist_ok=True)
                Path(config_out).write_text("CONFIG_FOO=y\n")
                Path(autoconf_out).write_text("#define CONFIG_FOO 1\n")
                # kconfig.py lists every Kconfig file it parsed.
                Path(kconfig_list_out).write_text(f"{zephyr_kconfig}\n{app_kconfig}\n")
            return MagicMock(returncode=0, stderr="")
        mock_run.side_effect = run_kconfig
        self.kconfig_mock.Kconfig.return_value.unique_defined_syms = []

        with patch('sys.argv', [
            'kconfig_gen_values.py',
            '--zephyr-base', str(self.zephyr_base),
            '--app-dir', app_dir,
            '--board', 'nrf52840dk',
            '--board-dir', str(board_dir),
            '--parent-platform', '//platforms:test',
            '--output-dir', output_dir,
        ]):
            with patch('kconfig_utils.generate_kconfig_dts'), \
                 patch('kconfig_gen_values.preprocess_dts') as mock_pre, \
                 patch('kconfig_gen_values.generate_edt_pickle'):
                mock_pre.return_value = ("merged.dts", [])
                kconfig_gen_values.main()
                self.assertEqual(mock_pre.call_args.kwargs.get("rel_base_dir"), os.path.abspath(output_dir))

        self.assertEqual(
            set(os.listdir(output_dir)),
            {"BUILD.bazel", ".config", "zephyr", "deps.txt", "dep_dirs.txt"},
        )

        real = os.path.realpath
        deps = Path(output_dir, "deps.txt").read_text().splitlines()
        dep_dirs = Path(output_dir, "dep_dirs.txt").read_text().splitlines()
        for lines in (deps, dep_dirs):
            self.assertEqual(lines, sorted(set(lines)))
            self.assertTrue(all(p == real(p) for p in lines))
            self.assertFalse([p for p in lines if (p + os.sep).startswith(real(output_dir) + os.sep)])

        self.assertIn(real(zephyr_kconfig), deps)
        self.assertIn(real(app_kconfig), deps)
        # Candidates that don't exist: creating app/boards/ with it adds a fragment.
        self.assertIn(real(os.path.join(app_dir, "boards", "nrf52840dk.conf")), deps)
        for path in [
            os.path.join(app_dir, "prj.conf"),
            str(board_dir / "board.yml"),
            str(board_dir / "Kconfig"),
            str(self.zephyr_base / "soc" / "nordic" / "nrf52" / "soc.yml"),
            str(self.zephyr_base / "scripts" / "kconfig" / "kconfig.py"),
            kconfig_gen_values.__file__,
            kconfig_utils.__file__,
        ]:
            self.assertIn(real(path), deps)
        # Directories walked for soc.yml files (scoped to soc/) and listed for arch/ Kconfigs.
        for path in [self.zephyr_base / "soc", self.zephyr_base / "soc" / "nordic" / "nrf52", self.zephyr_base / "arch"]:
            self.assertIn(real(str(path)), dep_dirs)
        self.assertNotIn(real(str(self.zephyr_base)), dep_dirs)

    def test_preprocess_dts_records_include_probes(self):
        board_dir = os.path.join(self.test_dir, "board")
        app_dir = os.path.join(self.test_dir, "app")
        output_dir = os.path.join(self.test_dir, "out")
        oot_root = os.path.join(self.test_dir, "oot")
        zephyr_base = str(self.zephyr_base)
        for d in [board_dir, app_dir, os.path.join(oot_root, "dts"),
                  os.path.join(zephyr_base, "dts", "common"), os.path.join(zephyr_base, "include", "zephyr")]:
            os.makedirs(d, exist_ok=True)
        Path(board_dir, "my_board.dts").write_text(
            '/dts-v1/;\n#include <common.dtsi>\n#include "local.dtsi"\n/ { model = "test"; };\n'
        )
        Path(board_dir, "local.dtsi").write_text("/ { local_node {}; };\n")
        Path(zephyr_base, "dts", "common", "common.dtsi").write_text("/ { common_node {}; };\n")
        extra_overlay = os.path.join(self.test_dir, "extra.overlay")
        Path(extra_overlay).write_text("/ { extra_node {}; };\n")

        args = MagicMock()
        args.board = "my_board"
        args.app_dir = app_dir
        args.oot_dts_roots = [oot_root]
        args.modules = []
        args.dtc_overlays = [extra_overlay]
        tracker = kconfig_utils.InputRecorder()

        with patch.dict(sys.modules), \
             patch.dict(os.environ, {"BOARD": "my_board", "BOARD_QUALIFIERS": "", "BOARD_REVISION": ""}):
            # Preprocess with the real pcpp rather than setUp's mocks.
            for name in [n for n in sys.modules if n == "pcpp" or n.startswith("pcpp.")]:
                del sys.modules[name]
            try:
                import pcpp.pcmd  # noqa: F401
            except ImportError:
                self.skipTest("pcpp is not available")
            merged_dts_path, _ = kconfig_gen_values.preprocess_dts(args, zephyr_base, output_dir, board_dir, tracker=tracker)

        merged = Path(merged_dts_path).read_text()
        self.assertIn("common_node", merged)
        self.assertIn("local_node", merged)
        self.assertIn("extra_node", merged)

        real = os.path.realpath
        deps = tracker.files
        # Every path tried for <common.dtsi>, in -I order: creating one of them
        # would shadow the header found now.
        for path in [
            os.path.join(oot_root, "dts", "common.dtsi"),
            os.path.join(zephyr_base, "include", "common.dtsi"),
            os.path.join(zephyr_base, "include", "zephyr", "common.dtsi"),
            os.path.join(zephyr_base, "dts", "common.dtsi"),
        ]:
            self.assertIn(real(path), deps)
        for path in [
            os.path.join(zephyr_base, "dts", "common", "common.dtsi"),
            os.path.join(board_dir, "local.dtsi"),
            os.path.join(board_dir, "my_board.dts"),
            extra_overlay,
        ]:
            self.assertIn(real(path), deps)
        # Missing include dirs (creating one adds an include path) and board.yml probes.
        for path in [
            os.path.join(oot_root, "include"),
            os.path.join(oot_root, "dts", "arm"),
            os.path.join(zephyr_base, "dts", "vendor"),
            os.path.join(board_dir, "board.yml"),
            os.path.join(board_dir, "board.yaml"),
        ]:
            self.assertIn(real(path), deps)

    def test_get_conf_files_records_missing_candidates(self):
        args = MagicMock()
        args.app_dir = os.path.join(self.test_dir, "app")
        os.makedirs(args.app_dir)
        board_dir = os.path.join(self.test_dir, "board")
        os.makedirs(board_dir)
        tracker = kconfig_utils.InputRecorder()

        with patch.dict(os.environ, {"BOARD": "nrf52840dk", "BOARD_QUALIFIERS": "nrf52840", "BOARD_REVISION": "1.0.0"}):
            self.assertEqual(kconfig_gen_values.get_conf_files(args, board_dir, tracker=tracker), [])

        real = os.path.realpath
        deps = tracker.files
        # app/boards/ doesn't exist; creating it with one of these adds a fragment.
        for name in ["nrf52840dk.conf", "nrf52840dk_nrf52840.conf", "nrf52840dk@1.0.0.conf"]:
            path = os.path.join(args.app_dir, "boards", name)
            self.assertIn(real(path), deps)
        for path in [
            os.path.join(board_dir, "nrf52840dk_defconfig"),
            os.path.join(board_dir, "revisions", "1_0_0_defconfig"),
            os.path.join(board_dir, "nrf52840dk_nrf52840_1_0_0_defconfig"),
            os.path.join(args.app_dir, "prj.conf"),
            os.path.join(args.app_dir, "Kconfig"),
        ]:
            self.assertIn(real(path), deps)

    def test_discover_overlays_records_missing_candidates(self):
        app_dir = os.path.join(self.test_dir, "app")
        board_dir = os.path.join(self.test_dir, "board_dir")
        os.makedirs(app_dir)
        os.makedirs(board_dir)
        tracker = kconfig_utils.InputRecorder()

        self.assertEqual(kconfig_gen_values.discover_overlays(app_dir, "board", "soc", "1.0.0", board_dir, tracker=tracker), [])

        real = os.path.realpath
        deps = tracker.files
        for name in ["board.overlay", "board_soc.overlay", "board_soc@1.0.0.overlay"]:
            path = os.path.join(app_dir, "boards", name)
            self.assertIn(real(path), deps)
        for path in [
            os.path.join(board_dir, "revisions", "1_0_0.overlay"),
            os.path.join(board_dir, "board_soc_1_0_0.overlay"),
            os.path.join(app_dir, "app.overlay"),
        ]:
            self.assertIn(real(path), deps)

    @patch('subprocess.run')
    def test_generate_edt_pickle_records_inputs(self, mock_run):
        output_dir = os.path.join(self.test_dir, "out")
        scripts_dts = self.zephyr_base / "scripts" / "dts"
        package = scripts_dts / "python-devicetree" / "src" / "devicetree"
        package.mkdir(parents=True)
        (scripts_dts / "gen_edt.py").touch()
        (package / "edtlib.py").touch()
        bindings = self.zephyr_base / "dts" / "bindings"
        (bindings / "vendor").mkdir(parents=True)
        (bindings / "vendor" / "foo.yaml").touch()
        (bindings / "vendor" / "notes.txt").touch()
        (bindings / "vendor-prefixes.txt").touch()
        oot_root = Path(self.test_dir) / "oot"
        oot_root.mkdir()

        tracker = kconfig_utils.InputRecorder()
        kconfig_gen_values.generate_edt_pickle(
            str(self.zephyr_base), output_dir, [oot_root, self.zephyr_base], "merged.dts", tracker=tracker
        )

        cmd = mock_run.call_args[0][0]
        self.assertIn(str(scripts_dts / "gen_edt.py"), cmd)
        ws_idx = cmd.index("--workspace-dir")
        self.assertEqual(cmd[ws_idx + 1], ".")
        real = lambda p: os.path.realpath(str(p))
        self.assertLessEqual({
            real(bindings / "vendor" / "foo.yaml"),
            real(bindings / "vendor-prefixes.txt"),
            real(scripts_dts / "gen_edt.py"),
            real(scripts_dts / "edtlib_logger.py"),
            real(package / "edtlib.py"),
            # Creating these would add or switch a bindings dir.
            real(oot_root / "zephyr" / "dts" / "bindings"),
            real(oot_root / "dts" / "bindings"),
            real(self.zephyr_base / "zephyr" / "dts" / "bindings"),
        }, tracker.files)
        self.assertNotIn(real(bindings / "vendor" / "notes.txt"), tracker.files)
        self.assertEqual(tracker.dirs, {real(bindings), real(bindings / "vendor")})

    def test_generate_kconfig_aggregations_records_inputs(self):
        board_dir = str(self.zephyr_base / "boards" / "arm" / "nrf52840dk")
        soc_dir = self.zephyr_base / "soc" / "nordic" / "nrf52"
        (soc_dir / "soc.yml").touch()
        (soc_dir / "Kconfig.soc").touch()
        (self.zephyr_base / "arch" / "arm" / "Kconfig").touch()
        Path(board_dir, "Kconfig.nrf52840dk").touch()
        missing_module = os.path.join(self.test_dir, "missing_module")
        args = MagicMock()
        args.modules = [missing_module]

        tracker = kconfig_utils.InputRecorder()
        output_dir = os.path.join(self.test_dir, "out")
        with patch.dict(os.environ, {"BOARD": "nrf52840dk"}):
            kconfig_gen_values.generate_kconfig_aggregations(
                str(self.zephyr_base), args, output_dir, board_dir, tracker=tracker
            )

        real = lambda p: os.path.realpath(str(p))
        self.assertLessEqual({
            real(soc_dir / "soc.yml"),
            real(soc_dir / "Kconfig.soc"),
            real(soc_dir / "Kconfig.defconfig"),  # Probed, missing.
            real(self.zephyr_base / "arch" / "arm" / "Kconfig"),
            real(os.path.join(board_dir, "Kconfig")),  # Probed, missing.
            real(os.path.join(board_dir, "Kconfig.nrf52840dk")),
            real(self.zephyr_base / "modules"),  # Missing: no Kconfig.modules entries.
            # Missing: creating it could declare a soc_root.
            real(os.path.join(missing_module, "zephyr", "module.yml")),
        }, tracker.files)
        self.assertLessEqual({
            real(self.zephyr_base / "soc"),
            real(self.zephyr_base / "soc" / "nordic"),
            real(soc_dir),
            real(self.zephyr_base / "arch"),
        }, tracker.dirs)
        self.assertNotIn(real(self.zephyr_base), tracker.dirs)

    def test_generate_bazel_build_filters_flags_by_kconfig_symbols_file(self):
        out_dir = os.path.join(self.test_dir, "out_filtered_flags")
        os.makedirs(out_dir, exist_ok=True)
        symbols_file = os.path.join(self.test_dir, "symbols.txt")
        Path(symbols_file).write_text("CONFIG_ALLOWED_SYM\n")

        def make_bool_sym(name, val):
            s = MagicMock()
            s.name = name
            s.str_value = val
            s.type = self.kconfig_mock.BOOL
            s.nodes = [MagicMock()]
            return s

        kconf = MagicMock()
        kconf.syms = {
            "ARCH_POSIX": MagicMock(str_value="y"),
            "SOC": MagicMock(str_value="inf_clock"),
        }
        kconf.unique_defined_syms = [
            make_bool_sym("ALLOWED_SYM", "y"),
            make_bool_sym("UNREFERENCED_SYM", "y"),
        ]

        args = MagicMock()
        args.app_dir = self.test_dir
        args.zephyr_base = str(self.zephyr_base)
        args.parent_platform = "@zephyr//boards/native/native_sim:native"
        args.kconfig_symbols_file = symbols_file

        kconfig_gen_values.generate_bazel_build(
            args, kconf, out_dir, self.kconfig_mock
        )

        build_content = Path(out_dir, "BUILD.bazel").read_text()
        self.assertIn(
            '"--@zephyr_kconfig//:CONFIG_ALLOWED_SYM=true"', build_content
        )
        self.assertNotIn("CONFIG_UNREFERENCED_SYM", build_content)

    def test_can_reuse_kconfig_dts(self):
        kconfig_dts = os.path.join(self.test_dir, "Kconfig.dts")
        Path(kconfig_dts).write_text("# Generated devicetree Kconfig\n")
        app_dir = os.path.join(self.test_dir, "app_reuse")
        board_dir = os.path.join(self.test_dir, "board_reuse")
        os.makedirs(app_dir, exist_ok=True)
        os.makedirs(board_dir, exist_ok=True)
        (self.zephyr_base / "dts" / "bindings").mkdir(parents=True, exist_ok=True)

        args = MagicMock()
        args.kconfig_dts_file = kconfig_dts
        args.app_dir = app_dir
        args.modules = []
        args.oot_dts_roots = []

        self.assertTrue(
            kconfig_gen_values._can_reuse_kconfig_dts(
                args, str(self.zephyr_base), board_dir
            )
        )

        # App with its own unshared dts/bindings cannot reuse shared Kconfig.dts
        os.makedirs(os.path.join(app_dir, "dts", "bindings"), exist_ok=True)
        self.assertFalse(
            kconfig_gen_values._can_reuse_kconfig_dts(
                args, str(self.zephyr_base), board_dir
            )
        )

        # If app_dir is also in oot_dts_roots, its bindings are already in shared Kconfig.dts
        args.oot_dts_roots = [app_dir]
        self.assertTrue(
            kconfig_gen_values._can_reuse_kconfig_dts(
                args, str(self.zephyr_base), board_dir
            )
        )

    def test_run_kconfig_in_process_evaluates_and_records_inputs(self):
        kconfigfunctions_mock = MagicMock()
        sys.modules["kconfigfunctions"] = kconfigfunctions_mock

        kconfig_root = str(self.zephyr_base / "Kconfig")
        conf_a = os.path.join(self.test_dir, "board_defconfig")
        conf_b = os.path.join(self.test_dir, "prj.conf")
        Path(conf_a).write_text("CONFIG_FOO=y\n")
        Path(conf_b).write_text("CONFIG_BAR=y\n")

        out_dir = os.path.join(self.test_dir, "out_in_proc")
        config_out = os.path.join(out_dir, ".config")
        autoconf_out = os.path.join(out_dir, "zephyr", "autoconf.h")

        mock_kconf = MagicMock()
        mock_kconf.srctree = str(self.zephyr_base)
        mock_kconf.kconfig_filenames = ["Kconfig", "arch/arm/Kconfig"]
        mock_kconf.warnings = []
        mock_kconf.y = MagicMock(tri_value=2)
        mock_kconf.syms = {}
        observed_edt = []

        def make_kconf(*_args, **_kwargs):
            observed_edt.append(kconfigfunctions_mock.edt)
            return mock_kconf

        self.kconfig_mock.Kconfig.side_effect = make_kconf

        def write_cfg(path):
            if path != os.devnull:
                Path(path).write_text("CONFIG_FOO=y\nCONFIG_BAR=y\n")

        def write_hdr(path):
            Path(path).write_text("#define CONFIG_FOO 1\n#define CONFIG_BAR 1\n")

        mock_kconf.write_config.side_effect = write_cfg
        mock_kconf.write_autoconf.side_effect = write_hdr

        dummy_edt = MagicMock()
        tracker = kconfig_utils.InputRecorder()
        kconf, _ = kconfig_gen_values.run_kconfig_in_process(
            str(self.zephyr_base),
            kconfig_root,
            [conf_a, conf_b],
            config_out,
            autoconf_out,
            tracker=tracker,
            edt=dummy_edt,
        )

        self.assertIs(kconf, mock_kconf)
        self.assertEqual(observed_edt, [dummy_edt])
        self.assertIsNone(kconfigfunctions_mock.edt)
        self.assertIsNone(kconfigfunctions_mock.edtlib)
        mock_kconf.load_config.assert_any_call(conf_a)
        mock_kconf.load_config.assert_any_call(conf_b, replace=False)
        self.kconfig_wrapper_mock.check_no_promptless_assign.assert_called_once_with(
            mock_kconf
        )
        self.kconfig_wrapper_mock.check_assigned_sym_values.assert_called_once_with(
            mock_kconf
        )
        self.kconfig_wrapper_mock.check_assigned_choice_values.assert_called_once_with(
            mock_kconf
        )
        self.assertTrue(os.path.isfile(config_out))
        self.assertTrue(os.path.isfile(autoconf_out))
        self.assertIn(os.path.realpath(kconfig_root), tracker.files)

        # Verify forced_input_configs ignores "set more than once" warnings
        self.kconfig_wrapper_mock.err.reset_mock()
        mock_kconf.warnings = ['warning: FOO (defined at Kconfig:1) was set more than once.']
        kconfig_gen_values.run_kconfig_in_process(
            str(self.zephyr_base),
            kconfig_root,
            [conf_a, conf_b],
            config_out,
            autoconf_out,
            tracker=tracker,
            edt=dummy_edt,
            forced_input_configs=True,
        )
        self.kconfig_wrapper_mock.err.assert_not_called()

    def test_generate_dts_headers_in_process_does_not_mutate_stdlib_pickle(self):
        import pickle as stdlib_pickle
        import types

        dts_dir = self.zephyr_base / "scripts" / "dts"
        dts_dir.mkdir(parents=True, exist_ok=True)
        gen_defines_py = dts_dir / "gen_defines.py"
        gen_defines_py.write_text("# stub\n")

        out_dir = os.path.join(self.test_dir, "out_dts_hdr")
        os.makedirs(out_dir, exist_ok=True)
        non_existent_pickle = os.path.join(out_dir, "missing_edt.pickle")

        orig_stdlib_load = stdlib_pickle.load
        dummy_edt = MagicMock()
        observed = {}

        fake_gen_defines = types.ModuleType("gen_defines")
        fake_gen_defines.pickle = stdlib_pickle

        def fake_main():
            observed["stdlib_load_during_main"] = stdlib_pickle.load
            observed["argv_during_main"] = list(sys.argv)
            with open(sys.argv[sys.argv.index("--edt-pickle") + 1], "rb") as f:
                observed["loaded_edt"] = fake_gen_defines.pickle.load(f)
            hdr_out = sys.argv[sys.argv.index("--header-out") + 1]
            Path(hdr_out).parent.mkdir(parents=True, exist_ok=True)
            Path(hdr_out).write_text("/* generated */\n")

        fake_gen_defines.main = fake_main

        tracker = kconfig_utils.InputRecorder()
        with patch.dict(sys.modules, {"gen_defines": fake_gen_defines}):
            kconfig_gen_values.generate_dts_headers(
                str(self.zephyr_base),
                out_dir,
                non_existent_pickle,
                tracker=tracker,
                edt=dummy_edt,
            )

        self.assertIs(observed["stdlib_load_during_main"], orig_stdlib_load)
        self.assertIs(observed["loaded_edt"], dummy_edt)
        self.assertIs(fake_gen_defines.pickle, stdlib_pickle)
        self.assertTrue(
            os.path.isfile(os.path.join(out_dir, "zephyr", "devicetree_generated.h"))
        )

    def _make_sb_kconf(self, values, user_values=None):
        user_values = user_values or {}
        syms = {}
        for name, val in values.items():
            sym = MagicMock()
            sym.str_value = val
            sym.user_value = user_values.get(name)
            syms[name] = sym
        sb_kconf = MagicMock()
        sb_kconf.syms = syms
        return sb_kconf

    def test_translate_sysbuild_kconfig_to_domain_bootloader_ram_load(self):
        sb_kconf = self._make_sb_kconf({
            "BOOTLOADER_MCUBOOT": "y",
            "MCUBOOT_MODE_RAM_LOAD": "y",
            "MCUBOOT_MODE_RAM_LOAD_WITH_REVERT": "n",
            "BOOT_SIGNATURE_TYPE_RSA": "y",
        })
        lines = kconfig_gen_values.translate_sysbuild_kconfig_to_domain(sb_kconf, "BOOTLOADER")
        self.assertIn("CONFIG_BOOT_RAM_LOAD=y", lines)
        self.assertIn("# CONFIG_BOOT_RAM_LOAD_REVERT is not set", lines)
        self.assertIn("# CONFIG_BOOT_SWAP_USING_MOVE is not set", lines)
        self.assertIn("CONFIG_BOOT_SIGNATURE_TYPE_RSA=y", lines)
        self.assertNotIn("CONFIG_BOOTLOADER_MCUBOOT=y", lines)

    def test_translate_sysbuild_kconfig_to_domain_main_ram_load(self):
        sb_kconf = self._make_sb_kconf({
            "BOOTLOADER_MCUBOOT": "y",
            "MCUBOOT_MODE_RAM_LOAD": "y",
            "MCUBOOT_MODE_RAM_LOAD_WITH_REVERT": "n",
            "MCUBOOT_RAM_LOAD_ALLOW_XIP": "y",
        })
        lines = kconfig_gen_values.translate_sysbuild_kconfig_to_domain(sb_kconf, "MAIN")
        self.assertIn("CONFIG_BOOTLOADER_MCUBOOT=y", lines)
        self.assertIn("CONFIG_MCUBOOT_BOOTLOADER_MODE_RAM_LOAD=y", lines)
        self.assertNotIn("CONFIG_MCUBOOT_BOOTLOADER_MODE_RAM_LOAD_WITH_REVERT=y", lines)
        self.assertNotIn("# CONFIG_XIP is not set", lines)

        # When MCUBOOT_RAM_LOAD_ALLOW_XIP is n, XIP is disabled
        sb_kconf_no_xip = self._make_sb_kconf({
            "BOOTLOADER_MCUBOOT": "y",
            "MCUBOOT_MODE_RAM_LOAD": "y",
            "MCUBOOT_RAM_LOAD_ALLOW_XIP": "n",
        })
        lines_no_xip = kconfig_gen_values.translate_sysbuild_kconfig_to_domain(sb_kconf_no_xip, "MAIN")
        self.assertIn("# CONFIG_XIP is not set", lines_no_xip)
        self.assertIn("CONFIG_FLASH_SIZE=0", lines_no_xip)

    def test_boot_signature_key_file_kconfig_default_and_multi_key(self):
        # Default value from Kconfig.sysbuild (user_value is None) with comma-separated keys
        sb_kconf = self._make_sb_kconf({
            "BOOTLOADER_MCUBOOT": "y",
            "BOOT_SIGNATURE_KEY_FILE": "key1.pem,key2.pem",
            "BOOT_ENCRYPTION": "y",
            "BOOT_ENCRYPTION_KEY_FILE": "enc.pem",
        })
        main_lines = kconfig_gen_values.translate_sysbuild_kconfig_to_domain(
            sb_kconf, "MAIN"
        )
        self.assertIn('CONFIG_MCUBOOT_SIGNATURE_KEY_FILE="key1.pem"', main_lines)
        self.assertIn('CONFIG_MCUBOOT_ENCRYPTION_KEY_FILE="enc.pem"', main_lines)

        boot_lines = kconfig_gen_values.translate_sysbuild_kconfig_to_domain(
            sb_kconf, "BOOTLOADER"
        )
        self.assertIn(
            'CONFIG_BOOT_SIGNATURE_KEY_FILE="key1.pem,key2.pem"', boot_lines
        )
        self.assertIn('CONFIG_BOOT_ENCRYPTION_KEY_FILE="enc.pem"', boot_lines)

    def test_generate_sysbuild_forced_config_bootloader_board_kconfig_sysbuild(self):
        sysbuild_dir = self.zephyr_base / "share" / "sysbuild"
        sysbuild_dir.mkdir(parents=True)
        (sysbuild_dir / "Kconfig").write_text("# dummy sysbuild Kconfig\n")

        board_dir = self.zephyr_base / "boards" / "arm" / "nrf52840dk"
        (board_dir / "Kconfig.sysbuild").write_text("choice MCUBOOT_MODE\n\tdefault MCUBOOT_MODE_RAM_LOAD\nendchoice\n")

        app_dir = os.path.join(self.test_dir, "mcuboot")
        os.makedirs(app_dir)
        output_dir = os.path.join(self.test_dir, "out")
        os.makedirs(output_dir)

        sb_kconf = self._make_sb_kconf({
            "BOOTLOADER_MCUBOOT": "y",
            "MCUBOOT_MODE_RAM_LOAD": "y",
            "MCUBOOT_MODE_RAM_LOAD_WITH_REVERT": "n",
            "BOOT_SIGNATURE_TYPE_RSA": "y",
        })
        sb_kconf.kconfig_filenames = [str(sysbuild_dir / "Kconfig"), str(board_dir / "Kconfig.sysbuild")]
        self.kconfig_mock.Kconfig.return_value = sb_kconf

        args = MagicMock()
        args.app_dir = app_dir
        args.sysbuild_app_dir = None
        args.app_name = "mcuboot"
        args.forced_conf_fragments = []
        tracker = kconfig_utils.InputRecorder()

        with patch.dict(os.environ, {"BOARD": "nrf52840dk", "BOARD_QUALIFIERS": "", "BOARD_REVISION": ""}):
            forced_path = kconfig_gen_values.generate_sysbuild_forced_config(
                str(self.zephyr_base), args, output_dir, str(board_dir), tracker=tracker
            )

        self.assertEqual(forced_path, os.path.join(output_dir, ".config.sysbuild"))
        self.assertTrue(os.path.exists(forced_path))
        content = Path(forced_path).read_text()
        self.assertIn("CONFIG_BOOT_RAM_LOAD=y", content)
        self.assertIn("# CONFIG_BOOT_RAM_LOAD_REVERT is not set", content)
        sb_kconf.syms["BOOTLOADER_MCUBOOT"].set_value.assert_called_once_with("y")

    def test_generate_sysbuild_forced_config_bootloader_uses_parent_sysbuild_app_dir(self):
        sysbuild_dir = self.zephyr_base / "share" / "sysbuild"
        sysbuild_dir.mkdir(parents=True)
        (sysbuild_dir / "Kconfig").write_text("# dummy sysbuild Kconfig\n")

        board_dir = self.zephyr_base / "boards" / "arm" / "nrf52840dk"
        mcuboot_dir = os.path.join(self.test_dir, "mcuboot_repo")
        parent_app_dir = os.path.join(self.test_dir, "parent_app")
        os.makedirs(mcuboot_dir)
        os.makedirs(parent_app_dir)
        parent_kconfig_sb = os.path.join(parent_app_dir, "Kconfig.sysbuild")
        Path(parent_kconfig_sb).write_text(
            'source "share/sysbuild/Kconfig"\nconfig BOOT_SIGNATURE_KEY_FILE\n\tdefault "parent_key.pem"\n'
        )
        output_dir = os.path.join(self.test_dir, "out_parent_sb")
        os.makedirs(output_dir)

        sb_kconf = self._make_sb_kconf({
            "BOOTLOADER_MCUBOOT": "y",
            "BOOT_SIGNATURE_KEY_FILE": "parent_key.pem",
        })
        sb_kconf.srctree = str(self.zephyr_base)
        sb_kconf.kconfig_filenames = [parent_kconfig_sb]
        self.kconfig_mock.Kconfig.return_value = sb_kconf

        args = MagicMock()
        args.app_dir = mcuboot_dir
        args.sysbuild_app_dir = parent_app_dir
        args.app_name = "mcuboot"
        args.forced_conf_fragments = []
        tracker = kconfig_utils.InputRecorder()

        with patch.dict(
            os.environ,
            {"BOARD": "nrf52840dk", "BOARD_QUALIFIERS": "", "BOARD_REVISION": ""},
        ):
            forced_path = kconfig_gen_values.generate_sysbuild_forced_config(
                str(self.zephyr_base),
                args,
                output_dir,
                str(board_dir),
                tracker=tracker,
            )

        self.kconfig_mock.Kconfig.assert_called_with(
            parent_kconfig_sb, warn_to_stderr=False
        )
        content = Path(forced_path).read_text()
        self.assertIn('CONFIG_BOOT_SIGNATURE_KEY_FILE="parent_key.pem"', content)

    def test_generate_sysbuild_forced_config_in_tree_mcuboot_test_not_bootloader(self):
        sysbuild_dir = self.zephyr_base / "share" / "sysbuild"
        sysbuild_dir.mkdir(parents=True)
        (sysbuild_dir / "Kconfig").write_text("# dummy sysbuild Kconfig\n")

        board_dir = self.zephyr_base / "boards" / "arm" / "nrf52840dk"
        (board_dir / "Kconfig.sysbuild").write_text(
            "choice MCUBOOT_MODE\n\tdefault MCUBOOT_MODE_RAM_LOAD\nendchoice\n"
        )

        # An in-tree test under <zephyr_base>/tests/subsys/dfu/mcuboot has
        # app_name="mcuboot" and basename="mcuboot" but is a normal test app
        # (MAIN), not the MCUboot bootloader image.
        test_app_dir = self.zephyr_base / "tests" / "subsys" / "dfu" / "mcuboot"
        test_app_dir.mkdir(parents=True)
        output_dir = os.path.join(self.test_dir, "out_dfu_test")
        os.makedirs(output_dir)
        soc_out_dir = os.path.join(output_dir, "soc")
        os.makedirs(soc_out_dir)
        Path(os.path.join(soc_out_dir, "Kconfig.sysbuild")).write_text(
            'osource "/some/soc/Kconfig.sysbuild"\n'
        )

        args = MagicMock()
        args.app_dir = str(test_app_dir)
        args.sysbuild_app_dir = None
        args.app_name = "mcuboot"
        args.forced_conf_fragments = []
        tracker = kconfig_utils.InputRecorder()

        with patch.dict(
            os.environ,
            {"BOARD": "nrf52840dk", "BOARD_QUALIFIERS": "", "BOARD_REVISION": ""},
        ):
            forced_path = kconfig_gen_values.generate_sysbuild_forced_config(
                str(self.zephyr_base),
                args,
                output_dir,
                str(board_dir),
                tracker=tracker,
            )

        self.assertIsNone(forced_path)

    def test_setup_environment_toolchain_variant_compiler_llvm_and_gcc(self):
        board_dir = str(self.zephyr_base / "boards" / "arm" / "nrf52840dk")
        output_dir = os.path.join(self.test_dir, "out_tc")

        args_llvm = MagicMock()
        args_llvm.board = "nrf52840dk"
        args_llvm.app_dir = self.test_dir
        args_llvm.toolchain_variant = "llvm"
        args_llvm.modules = []

        with patch.dict(os.environ, {}, clear=False):
            kconfig_gen_values.setup_environment(
                args_llvm,
                str(self.zephyr_base),
                output_dir,
                board_dir,
                tracker=kconfig_utils.InputRecorder(),
            )
            self.assertEqual(os.environ.get("ZEPHYR_TOOLCHAIN_VARIANT"), "zephyr")
            self.assertEqual(os.environ.get("TOOLCHAIN_VARIANT_COMPILER"), "llvm")
            self.assertEqual(os.environ.get("TOOLCHAIN_HAS_LIBCXX"), "y")
            self.assertIsNone(os.environ.get("TOOLCHAIN_HAS_GLIBCXX"))

        args_gcc = MagicMock()
        args_gcc.board = "nrf52840dk"
        args_gcc.app_dir = self.test_dir
        args_gcc.toolchain_variant = "gcc"
        args_gcc.modules = []

        with patch.dict(
            os.environ,
            {"TOOLCHAIN_VARIANT_COMPILER": "llvm", "TOOLCHAIN_HAS_LIBCXX": "y"},
            clear=False,
        ):
            kconfig_gen_values.setup_environment(
                args_gcc,
                str(self.zephyr_base),
                output_dir,
                board_dir,
                tracker=kconfig_utils.InputRecorder(),
            )
            self.assertEqual(os.environ.get("ZEPHYR_TOOLCHAIN_VARIANT"), "zephyr")
            self.assertEqual(os.environ.get("TOOLCHAIN_VARIANT_COMPILER"), "gnu")
            self.assertEqual(os.environ.get("TOOLCHAIN_HAS_GLIBCXX"), "y")
            self.assertIsNone(os.environ.get("TOOLCHAIN_HAS_LIBCXX"))

        args_host = MagicMock()
        args_host.board = "native_sim"
        args_host.app_dir = self.test_dir
        args_host.toolchain_variant = ""
        args_host.modules = []

        with patch.dict(os.environ, {}, clear=False):
            kconfig_gen_values.setup_environment(
                args_host,
                str(self.zephyr_base),
                output_dir,
                str(self.zephyr_base / "boards" / "native" / "native_sim"),
                tracker=kconfig_utils.InputRecorder(),
            )
            self.assertEqual(os.environ.get("ZEPHYR_TOOLCHAIN_VARIANT"), "host")
            self.assertEqual(os.environ.get("TOOLCHAIN_VARIANT_COMPILER"), "gnu")
            self.assertEqual(os.environ.get("TOOLCHAIN_HAS_GLIBCXX"), "y")
            self.assertIsNone(os.environ.get("TOOLCHAIN_HAS_LIBCXX"))

    def test_detect_pre_dt_board_compiler_elseif_else_and_leading_slash(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            Path(tmpdir, "pre_dt_board.cmake").write_text(
                'if(BOARD_QUALIFIERS MATCHES "^/soc_a/cm85")\n'
                '  set(TOOLCHAIN_VARIANT_COMPILER "llvm")\n'
                'elseif(BOARD_QUALIFIERS MATCHES "/dsp")\n'
                '  set(TOOLCHAIN_VARIANT_COMPILER "xt-clang")\n'
                'elseif(NOT BOARD_QUALIFIERS MATCHES "/m0")\n'
                '  set(TOOLCHAIN_VARIANT_COMPILER "clang")\n'
                'else()\n'
                '  set(TOOLCHAIN_VARIANT_COMPILER "gnu")\n'
                'endif()\n',
                encoding="utf-8",
            )
            self.assertEqual(
                kconfig_gen_values._detect_pre_dt_board_compiler(tmpdir, "soc_a/cm85"),
                "llvm",
            )
            self.assertEqual(
                kconfig_gen_values._detect_pre_dt_board_compiler(tmpdir, "soc_a/dsp5"),
                "xt-clang",
            )
            self.assertEqual(
                kconfig_gen_values._detect_pre_dt_board_compiler(tmpdir, "soc_a/cm52"),
                "clang",
            )
            self.assertEqual(
                kconfig_gen_values._detect_pre_dt_board_compiler(tmpdir, "soc_a/m0"),
                "gnu",
            )

    def test_setup_environment_pre_dt_board_cmake_fallback(self):
        board_dir = self.zephyr_base / "boards" / "arm" / "custom_dk"
        board_dir.mkdir(parents=True, exist_ok=True)
        (board_dir / "pre_dt_board.cmake").write_text(
            'if(BOARD_QUALIFIERS MATCHES "cm85|cm52" AND NOT DEFINED ENV{ZEPHYR_TOOLCHAIN_VARIANT})\n'
            '  set(TOOLCHAIN_VARIANT_COMPILER "llvm" CACHE STRING "compiler")\n'
            "endif()\n"
        )
        output_dir = os.path.join(self.test_dir, "out_predt")

        args_cm85 = MagicMock()
        args_cm85.board = "custom_dk/soc_a/cm85"
        args_cm85.app_dir = self.test_dir
        args_cm85.toolchain_variant = ""
        args_cm85.modules = []
        tracker = kconfig_utils.InputRecorder()

        with patch.dict(os.environ, {}, clear=False):
            kconfig_gen_values.setup_environment(
                args_cm85,
                str(self.zephyr_base),
                output_dir,
                str(board_dir),
                tracker=tracker,
            )
            self.assertEqual(os.environ.get("TOOLCHAIN_VARIANT_COMPILER"), "llvm")
            self.assertEqual(os.environ.get("TOOLCHAIN_HAS_LIBCXX"), "y")
        self.assertIn(os.path.realpath(str(board_dir / "pre_dt_board.cmake")), tracker.files)

        args_dsp = MagicMock()
        args_dsp.board = "custom_dk/soc_a/dsp0"
        args_dsp.app_dir = self.test_dir
        args_dsp.toolchain_variant = ""
        args_dsp.modules = []
        with patch.dict(os.environ, {}, clear=False):
            kconfig_gen_values.setup_environment(
                args_dsp,
                str(self.zephyr_base),
                output_dir,
                str(board_dir),
                tracker=kconfig_utils.InputRecorder(),
            )
            self.assertEqual(os.environ.get("TOOLCHAIN_VARIANT_COMPILER"), "gnu")

    def test_generate_sysbuild_forced_config_companion_excludes_main_mcuboot(self):
        sysbuild_dir = self.zephyr_base / "share" / "sysbuild"
        sysbuild_dir.mkdir(parents=True, exist_ok=True)
        (sysbuild_dir / "Kconfig").write_text("# dummy sysbuild Kconfig\n")

        board_dir = self.zephyr_base / "boards" / "arm" / "nrf52840dk"
        parent_app_dir = os.path.join(self.test_dir, "main_cm85_app")
        companion_app_dir = os.path.join(self.test_dir, "companion_cm52_app")
        os.makedirs(parent_app_dir)
        os.makedirs(companion_app_dir)
        Path(os.path.join(parent_app_dir, "sysbuild.yml")).write_text(
            'helpers:\n  mcuboot:\n    target: "@mcuboot//:mcuboot"\n'
            '  cm52:\n    target: "//companion_cm52_app"\n'
        )
        output_dir = os.path.join(self.test_dir, "out_companion")
        os.makedirs(output_dir)

        sb_kconf = self._make_sb_kconf({
            "BOOTLOADER_MCUBOOT": "y",
            "MCUBOOT_MODE_RAM_LOAD_WITH_REVERT": "y",
            "COMPILER_WARNINGS_AS_ERRORS": "y",
        })
        sb_kconf.srctree = str(self.zephyr_base)
        sb_kconf.kconfig_filenames = [str(sysbuild_dir / "Kconfig")]
        self.kconfig_mock.Kconfig.return_value = sb_kconf

        args = MagicMock()
        args.app_dir = companion_app_dir
        args.sysbuild_app_dir = parent_app_dir
        args.app_name = "companion_cm52_app"
        args.forced_conf_fragments = []
        tracker = kconfig_utils.InputRecorder()

        with patch.dict(
            os.environ,
            {"BOARD": "nrf52840dk", "BOARD_QUALIFIERS": "", "BOARD_REVISION": ""},
        ):
            forced_path = kconfig_gen_values.generate_sysbuild_forced_config(
                str(self.zephyr_base),
                args,
                output_dir,
                str(board_dir),
                tracker=tracker,
            )

        self.assertIsNotNone(forced_path)
        content = Path(forced_path).read_text()
        self.assertIn("CONFIG_COMPILER_WARNINGS_AS_ERRORS=y", content)
        self.assertNotIn("CONFIG_BOOTLOADER_MCUBOOT", content)
        self.assertNotIn("CONFIG_MCUBOOT_BOOTLOADER_MODE", content)

    def test_external_mcuboot_discovers_board_and_sysbuild_overrides_in_order(self):
        board_dir = os.path.join(self.test_dir, "custom_dk")
        mcuboot_dir = os.path.join(
            self.test_dir, "external", "mcuboot+", "boot", "zephyr"
        )
        parent_app_dir = os.path.join(self.test_dir, "parent_app")
        os.makedirs(board_dir)
        os.makedirs(mcuboot_dir)
        os.makedirs(os.path.join(parent_app_dir, "sysbuild"))

        board_defconfig = os.path.join(board_dir, "custom_dk_defconfig")
        mcuboot_prj = os.path.join(mcuboot_dir, "prj.conf")
        board_mcuboot_conf = os.path.join(board_dir, "mcuboot.conf")
        sb_mcuboot_conf = os.path.join(parent_app_dir, "sysbuild", "mcuboot.conf")
        board_mcuboot_ov = os.path.join(board_dir, "mcuboot.overlay")
        sb_mcuboot_ov = os.path.join(parent_app_dir, "sysbuild", "mcuboot.overlay")

        for p in (
            board_defconfig,
            mcuboot_prj,
            board_mcuboot_conf,
            sb_mcuboot_conf,
            board_mcuboot_ov,
            sb_mcuboot_ov,
        ):
            Path(p).write_text("")

        args = MagicMock()
        args.zephyr_base = str(self.zephyr_base)
        args.app_dir = mcuboot_dir
        args.sysbuild_app_dir = parent_app_dir
        args.app_name = "zephyr_project"
        tracker = kconfig_utils.InputRecorder()

        with patch.dict(
            os.environ,
            {
                "BOARD": "custom_dk",
                "BOARD_QUALIFIERS": "soc_a/cm85",
                "BOARD_REVISION": "revC",
            },
        ):
            confs = kconfig_gen_values.get_conf_files(
                args, board_dir, tracker=tracker
            )
            overlays = kconfig_gen_values.discover_overlays(
                mcuboot_dir,
                "custom_dk",
                "soc_a/cm85",
                "revC",
                board_dir,
                "zephyr_project",
                tracker=tracker,
                sysbuild_app_dir=parent_app_dir,
                zephyr_base=str(self.zephyr_base),
            )

        self.assertEqual(
            confs,
            [board_defconfig, mcuboot_prj, board_mcuboot_conf, sb_mcuboot_conf],
        )
        self.assertEqual(overlays, [board_mcuboot_ov, sb_mcuboot_ov])

    def test_board_revision_kconfig_and_dts_cpp_define_from_default_yaml(self):
        board_dir = os.path.join(self.test_dir, "custom_dk_rev")
        app_dir = os.path.join(self.test_dir, "app_rev")
        out_dir = os.path.join(self.test_dir, "out_rev")
        os.makedirs(board_dir)
        os.makedirs(app_dir)
        Path(board_dir, "board.yml").write_text(
            "boards:\n"
            "  - name: custom_dk\n"
            "    revision:\n"
            "      format: custom\n"
            "      default: revC\n"
            "      revisions:\n"
            "        - name: revA\n"
            "        - name: revC\n"
        )
        Path(board_dir, "custom_dk.dts").write_text(
            '/dts-v1/;\n/ {\n#ifdef BOARD_REVISION_REVC\n    rev_c_node {};\n#endif\n};\n'
        )
        (self.zephyr_base / "soc" / "nordic" / "nrf52" / "soc.yml").touch()

        args = MagicMock()
        args.board = "custom_dk/soc_a/cm85"
        args.app_dir = app_dir
        args.sysbuild_app_dir = None
        args.app_name = "app_rev"
        args.toolchain_variant = "llvm"
        args.modules = []
        args.oot_dts_roots = []
        args.dtc_overlays = []
        tracker = kconfig_utils.InputRecorder()

        with patch.dict(os.environ, {}, clear=False):
            kconfig_gen_values.setup_environment(
                args, str(self.zephyr_base), out_dir, board_dir, tracker=tracker
            )
            self.assertEqual(os.environ.get("BOARD_REVISION"), "revC")
            kconfig_gen_values.generate_kconfig_aggregations(
                str(self.zephyr_base), args, out_dir, board_dir, tracker=tracker
            )
            boards_kconf = Path(out_dir, "boards", "Kconfig").read_text()
            self.assertIn("config BOARD_REVISION_REVC\n\tdef_bool y\n", boards_kconf)

            with patch.dict(sys.modules):
                for name in [
                    n for n in sys.modules if n == "pcpp" or n.startswith("pcpp.")
                ]:
                    del sys.modules[name]
                try:
                    import pcpp.pcmd  # noqa: F401
                except ImportError:
                    self.skipTest("pcpp is not available")
                merged_dts, _ = kconfig_gen_values.preprocess_dts(
                    args,
                    str(self.zephyr_base),
                    out_dir,
                    board_dir,
                    tracker=tracker,
                )
            self.assertIn("rev_c_node", Path(merged_dts).read_text())

    def test_get_k_heap_mem_pool_size_and_zvfs_open_size(self):
        def make_sym(name, val):
            s = MagicMock()
            s.name = name
            s.str_value = str(val)
            s.nodes = [MagicMock()]
            return s

        kconf = MagicMock()
        syms = {
            "KERNEL_MEM_POOL": make_sym("KERNEL_MEM_POOL", "y"),
            "HEAP_MEM_POOL_SIZE": make_sym("HEAP_MEM_POOL_SIZE", "256"),
            "HEAP_MEM_POOL_ADD_SIZE_ACPI": make_sym(
                "HEAP_MEM_POOL_ADD_SIZE_ACPI", "512"
            ),
            "HEAP_MEM_POOL_ADD_SIZE_NET": make_sym(
                "HEAP_MEM_POOL_ADD_SIZE_NET", "1024"
            ),
            "ZVFS": make_sym("ZVFS", "y"),
            "ZVFS_OPEN_MAX": make_sym("ZVFS_OPEN_MAX", "4"),
            "ZVFS_OPEN_ADD_SIZE_POSIX": make_sym(
                "ZVFS_OPEN_ADD_SIZE_POSIX", "8"
            ),
        }
        kconf.syms = syms
        kconf.unique_defined_syms = list(syms.values())

        # Sums HEAP_MEM_POOL_ADD_SIZE_* (512 + 1024 = 1536) > HEAP_MEM_POOL_SIZE (256)
        self.assertEqual(kconfig_gen_values._get_k_heap_mem_pool_size(kconf), 1536)
        self.assertEqual(kconfig_gen_values._get_zvfs_open_size(kconf), 8)

        # HEAP_MEM_POOL_IGNORE_MIN forces HEAP_MEM_POOL_SIZE even when smaller
        syms["HEAP_MEM_POOL_IGNORE_MIN"] = make_sym(
            "HEAP_MEM_POOL_IGNORE_MIN", "y"
        )
        self.assertEqual(kconfig_gen_values._get_k_heap_mem_pool_size(kconf), 256)

        # Larger explicit HEAP_MEM_POOL_SIZE wins when IGNORE_MIN is off
        syms["HEAP_MEM_POOL_IGNORE_MIN"] = make_sym(
            "HEAP_MEM_POOL_IGNORE_MIN", "n"
        )
        syms["HEAP_MEM_POOL_SIZE"] = make_sym("HEAP_MEM_POOL_SIZE", "4096")
        self.assertEqual(kconfig_gen_values._get_k_heap_mem_pool_size(kconf), 4096)

        # KERNEL_MEM_POOL=n emits 0 so #if (K_HEAP_MEM_POOL_SIZE > 0) stays -Wundef clean
        syms["KERNEL_MEM_POOL"] = make_sym("KERNEL_MEM_POOL", "n")
        self.assertEqual(kconfig_gen_values._get_k_heap_mem_pool_size(kconf), 0)

    def test_app_version_env_vars_and_header_generation(self):
        (self.zephyr_base / "VERSION").write_text(
            "VERSION_MAJOR = 4\nVERSION_MINOR = 4\nPATCHLEVEL = 2\n"
            "VERSION_TWEAK = 0\nEXTRAVERSION =\n"
        )
        (self.zephyr_base / "version.h.in").write_text(
            "#ifndef _@VERSION_TYPE@_VERSION_H_\n"
            "#define _@VERSION_TYPE@_VERSION_H_\n"
            "#cmakedefine ZEPHYR_VERSION_CODE @ZEPHYR_VERSION_CODE@\n"
            "#define @VERSION_TYPE@VERSION @@VERSION_TYPE@VERSION@\n"
            "#define @VERSION_TYPE@_VERSION_MAJOR @@VERSION_TYPE@_VERSION_MAJOR@\n"
            "#define @VERSION_TYPE@_EXTRAVERSION @@VERSION_TYPE@_VERSION_EXTRA@\n"
            '#define @VERSION_TYPE@_VERSION_STRING "@@VERSION_TYPE@_VERSION_STRING@"\n'
            '#define @VERSION_TYPE@_VERSION_EXTENDED_STRING "@@VERSION_TYPE@_VERSION_EXTENDED_STRING@"\n'
            '#define @VERSION_TYPE@_VERSION_TWEAK_STRING "@@VERSION_TYPE@_VERSION_TWEAK_STRING@"\n'
            "#define @BUILD_VERSION_NAME@ @@BUILD_VERSION_NAME@@\n"
            "#endif\n"
        )

        # Test module-root VERSION fallback for @mcuboot (boot/zephyr)
        mcuboot_root = Path(self.test_dir) / "external" / "mcuboot+"
        mcuboot_app = mcuboot_root / "boot" / "zephyr"
        mcuboot_app.mkdir(parents=True)
        (mcuboot_root / "VERSION").write_text(
            "VERSION_MAJOR = 2\nVERSION_MINOR = 4\nPATCHLEVEL = 0\n"
            "VERSION_TWEAK = 99\nEXTRAVERSION = rc1\n"
        )

        out_dir = os.path.join(self.test_dir, "out_app_ver")
        board_dir = str(self.zephyr_base / "boards" / "arm" / "nrf52840dk")
        args = MagicMock()
        args.board = "nrf52840dk"
        args.app_dir = str(mcuboot_app)
        args.toolchain_variant = "llvm"
        args.modules = []
        args.parent_platform = "//platforms:test"
        args.kconfig_symbols_file = None
        tracker = kconfig_utils.InputRecorder()

        with patch.dict(os.environ, {}, clear=False):
            kconfig_gen_values.setup_environment(
                args, str(self.zephyr_base), out_dir, board_dir, tracker=tracker
            )
            self.assertEqual(os.environ.get("KERNELVERSION"), "0x4040200")
            self.assertEqual(os.environ.get("VERSION_MAJOR"), "2")
            self.assertEqual(os.environ.get("APP_VERSION_MAJOR"), "2")
            self.assertEqual(os.environ.get("APP_VERSION_MINOR"), "4")
            self.assertEqual(os.environ.get("APP_PATCHLEVEL"), "0")
            self.assertEqual(os.environ.get("APP_TWEAK"), "99")
            self.assertEqual(os.environ.get("APP_VERSION_STRING"), "2.4.0-rc1")
            self.assertEqual(
                os.environ.get("APP_VERSION_EXTENDED_STRING"), "2.4.0-rc1+99"
            )
            self.assertEqual(
                os.environ.get("APP_VERSION_TWEAK_STRING"), "2.4.0+99"
            )
            self.assertEqual(os.environ.get("APPVERSION"), "2.4.0-rc1")

        hdr_path = kconfig_gen_values.generate_app_version_header(
            str(self.zephyr_base), str(mcuboot_app), out_dir, tracker=tracker
        )
        self.assertIsNotNone(hdr_path)
        hdr = Path(hdr_path).read_text()
        self.assertIn("/* #undef ZEPHYR_VERSION_CODE */", hdr)
        self.assertIn("#define APP_EXTRAVERSION rc1", hdr)
        self.assertIn('#define APP_VERSION_STRING "2.4.0-rc1"', hdr)
        self.assertIn('#define APP_VERSION_EXTENDED_STRING "2.4.0-rc1+99"', hdr)
        self.assertIn('#define APP_VERSION_TWEAK_STRING "2.4.0+99"', hdr)
        self.assertIn("#define APP_BUILD_VERSION v2.4.0-rc1", hdr)
        self.assertNotIn("@", hdr)

        # Kernel version rendering with empty EXTRAVERSION followed by another key
        (self.zephyr_base / "VERSION").write_text(
            "VERSION_MAJOR = 4\nVERSION_MINOR = 4\nPATCHLEVEL = 2\n"
            "EXTRAVERSION =\nVERSION_TWEAK = 0\n"
        )
        kparsed = kconfig_gen_values._parse_zephyr_version_file(
            str(self.zephyr_base / "VERSION")
        )
        self.assertEqual(kparsed["extra"], "")
        self.assertEqual(kparsed["tweak"], 0)
        khdr = kconfig_gen_values._render_version_header(
            (self.zephyr_base / "version.h.in").read_text(), kparsed, "KERNEL"
        )
        self.assertIn("#define ZEPHYR_VERSION_CODE 263170", khdr)
        self.assertIn("#define KERNEL_EXTRAVERSION ", khdr)
        self.assertIn('#define KERNEL_VERSION_STRING "4.4.2"', khdr)
        self.assertIn('#define KERNEL_VERSION_TWEAK_STRING "4.4.2+0"', khdr)
        self.assertIn("#define BUILD_VERSION v4.4.2", khdr)
        self.assertNotIn("@", khdr)

    def test_shields_env_kconfig_dts_overlays_and_conf_precedence(self):
        board_dir = Path(self.test_dir) / "boards" / "vendor" / "custom_dk"
        board_dir.mkdir(parents=True)
        (board_dir / "custom_dk_soc_a_cm85.dts").write_text(
            "/dts-v1/;\n/ { board_node {}; };\n"
        )
        (board_dir / "custom_dk_defconfig").write_text("CONFIG_BOARD_BASE=y\n")

        # In-tree multi-shield directory (waveshare_dsi_lcd)
        ws_dir = self.zephyr_base / "boards" / "shields" / "waveshare_dsi_lcd"
        (ws_dir / "boards" / "waveshare_13_3inch_dsi_lcd").mkdir(parents=True)
        (ws_dir / "shield.yml").write_text(
            "shields:\n"
            "  - name: waveshare_7inch_dsi_lcd_c\n"
            "  - name: waveshare_13_3inch_dsi_lcd\n"
        )
        (ws_dir / "Kconfig.shield").write_text(
            "config SHIELD_WAVESHARE_13_3INCH_DSI_LCD\n"
            "\tdef_bool $(shields_list_contains,waveshare_13_3inch_dsi_lcd)\n"
        )
        (ws_dir / "waveshare_13_3inch_dsi_lcd.overlay").write_text(
            "/ { ws_panel_node {}; };\n"
        )
        (
            ws_dir
            / "boards"
            / "waveshare_13_3inch_dsi_lcd"
            / "custom_dk_soc_a_cm85.overlay"
        ).write_text("/ { ws_board_node {}; };\n")

        # Out-of-tree shield directory (ext_m2_wifi_bt) with custom bindings + conf
        oot_root = Path(self.test_dir) / "oot_board_root"
        m2_dir = oot_root / "boards" / "shields" / "ext_m2_wifi_bt"
        (m2_dir / "boards" / "ext_m2_wifi").mkdir(parents=True)
        (m2_dir / "dts" / "bindings").mkdir(parents=True)
        (m2_dir / "include").mkdir(parents=True)
        (m2_dir / "include" / "m2_pins.h").write_text("#define M2_PIN 7\n")
        (m2_dir / "shield.yml").write_text("shields:\n  - name: ext_m2_wifi\n")
        (m2_dir / "Kconfig.shield").write_text(
            "config SHIELD_EXT_M2_WIFI\n"
            "\tdef_bool $(shields_list_contains,ext_m2_wifi)\n"
        )
        (m2_dir / "Kconfig.defconfig").write_text(
            "if SHIELD_EXT_M2_WIFI\nconfig WIFI_EXT\n\tdefault y\nendif\n"
        )
        (m2_dir / "ext_m2_wifi.overlay").write_text(
            '#include <m2_pins.h>\n/ { m2_node { pin = <M2_PIN>; }; };\n'
        )
        (m2_dir / "boards" / "ext_m2_wifi" / "custom_dk_soc_a_cm85.overlay").write_text(
            "/ { m2_board_node {}; };\n"
        )
        m2_conf = m2_dir / "ext_m2_wifi.conf"
        m2_board_conf = (
            m2_dir / "boards" / "ext_m2_wifi" / "custom_dk_soc_a_cm85.conf"
        )
        m2_conf.write_text("CONFIG_WIFI=y\n")
        m2_board_conf.write_text("CONFIG_BT=y\n")

        app_dir = Path(self.test_dir) / "shield_app"
        (app_dir / "boards").mkdir(parents=True)
        app_prj = app_dir / "prj.conf"
        app_board_conf = app_dir / "boards" / "custom_dk_soc_a_cm85.conf"
        app_overlay = app_dir / "app.overlay"
        app_prj.write_text("CONFIG_MAIN_STACK_SIZE=2048\n")
        app_board_conf.write_text("CONFIG_MAIN_STACK_SIZE=4096\n")
        app_overlay.write_text("/ { app_fallback_node {}; };\n")

        (self.zephyr_base / "soc" / "nordic" / "nrf52" / "soc.yml").touch()
        (self.zephyr_base / "dts" / "bindings").mkdir(parents=True, exist_ok=True)
        kconfig_dts = Path(self.test_dir) / "Kconfig.dts"
        kconfig_dts.write_text("# cached\n")

        out_dir = Path(self.test_dir) / "out_shields"
        args = MagicMock()
        args.zephyr_base = str(self.zephyr_base)
        args.board = "custom_dk/soc_a/cm85"
        args.app_dir = str(app_dir)
        args.sysbuild_app_dir = None
        args.app_name = "shield_app"
        args.toolchain_variant = "llvm"
        args.modules = []
        args.oot_dts_roots = [str(oot_root), str(self.zephyr_base / "boards")]
        args.dtc_overlays = []
        args.shields = ["waveshare_13_3inch_dsi_lcd", "ext_m2_wifi"]
        args.kconfig_dts_file = str(kconfig_dts)
        tracker = kconfig_utils.InputRecorder()

        with patch.dict(os.environ, {"SHIELD": "stale_host"}, clear=False):
            kconfig_gen_values.setup_environment(
                args,
                str(self.zephyr_base),
                str(out_dir),
                str(board_dir),
                tracker=tracker,
            )
            self.assertNotIn("SHIELD", os.environ)
            self.assertEqual(
                os.environ.get("SHIELD_AS_LIST"),
                "waveshare_13_3inch_dsi_lcd;ext_m2_wifi",
            )

            kconfig_gen_values.generate_kconfig_aggregations(
                str(self.zephyr_base),
                args,
                str(out_dir),
                str(board_dir),
                tracker=tracker,
            )
            kshield_txt = (out_dir / "Kconfig.shield").read_text()
            kdef_txt = (out_dir / "Kconfig.shield.defconfig").read_text()
            self.assertIn(str((m2_dir / "Kconfig.shield").resolve()), kshield_txt)
            self.assertNotIn("waveshare_dsi_lcd", kshield_txt)
            self.assertIn(str((m2_dir / "Kconfig.defconfig").resolve()), kdef_txt)

            confs = kconfig_gen_values.get_conf_files(
                args, str(board_dir), tracker=tracker
            )
            self.assertEqual(
                confs,
                [
                    str(board_dir / "custom_dk_defconfig"),
                    str(app_prj),
                    str(app_board_conf),
                    str(m2_conf.resolve()),
                    str(m2_board_conf.resolve()),
                ],
            )

            with patch.dict(sys.modules):
                for name in [
                    n for n in sys.modules if n == "pcpp" or n.startswith("pcpp.")
                ]:
                    del sys.modules[name]
                try:
                    import pcpp.pcmd  # noqa: F401
                except ImportError:
                    self.skipTest("pcpp is not available")
                merged_dts, dts_roots = kconfig_gen_values.preprocess_dts(
                    args,
                    str(self.zephyr_base),
                    str(out_dir),
                    str(board_dir),
                    tracker=tracker,
                )

            merged = Path(merged_dts).read_text()
            # Verify exact merge order: board -> waveshare -> waveshare/board -> m2 -> m2/board -> app.overlay
            positions = [
                merged.index("board_node"),
                merged.index("ws_panel_node"),
                merged.index("ws_board_node"),
                merged.index("m2_node"),
                merged.index("pin = <7>"),
                merged.index("m2_board_node"),
                merged.index("app_fallback_node"),
            ]
            self.assertEqual(positions, sorted(positions))
            self.assertIn(m2_dir.resolve(), [p.resolve() for p in dts_roots])
            # Custom shield bindings directory prevents reusing global Kconfig.dts
            self.assertFalse(
                kconfig_gen_values._can_reuse_kconfig_dts(
                    args,
                    str(self.zephyr_base),
                    str(board_dir),
                    extra_roots=dts_roots,
                )
            )

    def test_helper_name_arg_and_shared_app_dir_child_domain(self):
        app_dir = Path(self.test_dir) / "shared_pkg_app"
        app_dir.mkdir()
        (app_dir / "sysbuild.conf").write_text("SB_CONFIG_BOOTLOADER_MCUBOOT=y\n")
        board_dir = self.zephyr_base / "boards" / "arm" / "nrf52840dk"

        with patch(
            "sys.argv",
            [
                "kconfig_gen_values.py",
                "--zephyr-base",
                str(self.zephyr_base),
                "--app-dir",
                str(app_dir),
                "--board",
                "nrf52840dk",
                "--board-dir",
                str(board_dir),
                "--parent-platform",
                "//platforms:test",
                "--output-dir",
                os.path.join(self.test_dir, "out_helper"),
                "--sysbuild-app-dir",
                str(app_dir),
                "--helper-name",
                "cm52",
            ],
        ):
            parsed = kconfig_gen_values.parse_args()
        self.assertEqual(parsed.helper_name, "cm52")

        # Parent and helper share app_dir: child domain only when helper_name is set
        self.assertFalse(
            kconfig_gen_values._is_sysbuild_child_domain(str(app_dir), str(app_dir), "")
        )
        self.assertTrue(
            kconfig_gen_values._is_sysbuild_child_domain(
                str(app_dir), str(app_dir), "cm52"
            )
        )
        self.assertEqual(
            kconfig_gen_values._resolve_effective_app_name(
                str(app_dir), "m52_app", str(self.zephyr_base), "cm52"
            ),
            "cm52",
        )

        # Verify shared-app_dir helper resolves as COMPANION (no MAIN BOOTLOADER_MCUBOOT)
        sb_kconfig_dir = self.zephyr_base / "share" / "sysbuild"
        sb_kconfig_dir.mkdir(parents=True, exist_ok=True)
        (sb_kconfig_dir / "Kconfig").write_text(
            'config BOOTLOADER_MCUBOOT\n\tbool "MCUboot"\n'
        )
        sb_kconf = self._make_sb_kconf({"BOOTLOADER_MCUBOOT": "y"})
        sb_kconf.kconfig_filenames = [str(sb_kconfig_dir / "Kconfig")]
        self.kconfig_mock.Kconfig.return_value = sb_kconf
        out_dir = Path(self.test_dir) / "out_companion"
        out_dir.mkdir()
        tracker = kconfig_utils.InputRecorder()
        with patch.dict(os.environ, {"BOARD": "nrf52840dk", "srctree": str(self.zephyr_base)}, clear=False):
            forced_path = kconfig_gen_values.generate_sysbuild_forced_config(
                str(self.zephyr_base),
                parsed,
                str(out_dir),
                str(board_dir),
                tracker=tracker,
            )
        # COMPANION receives no MAIN MCUboot forced configs
        self.assertIsNone(forced_path)

        # Contrast: without --helper-name, same app_dir resolves as MAIN and emits BOOTLOADER_MCUBOOT
        parsed_main = MagicMock()
        parsed_main.app_dir = str(app_dir)
        parsed_main.app_name = "main"
        parsed_main.helper_name = ""
        parsed_main.sysbuild_app_dir = str(app_dir)
        parsed_main.forced_conf_fragments = []
        with patch.dict(os.environ, {"BOARD": "nrf52840dk", "srctree": str(self.zephyr_base)}, clear=False):
            forced_main = kconfig_gen_values.generate_sysbuild_forced_config(
                str(self.zephyr_base),
                parsed_main,
                str(out_dir),
                str(board_dir),
                tracker=tracker,
            )
        self.assertIsNotNone(forced_main)
        self.assertIn("CONFIG_BOOTLOADER_MCUBOOT=y", Path(forced_main).read_text())

    def test_sysbuild_application_config_dir_kconfig_and_overlay_precedence(self):
        board_dir = self.zephyr_base / "boards" / "custom" / "ref_dk"
        board_dir.mkdir(parents=True, exist_ok=True)
        (board_dir / "ref_dk.dts").write_text('/dts-v1/;\n/ { base_node {}; };\n')
        (board_dir / "ref_dk_defconfig").write_text("CONFIG_BOARD_BASE=y\n")
        (board_dir / "cm52.conf").write_text("CONFIG_BOARD_HELPER=y\n")

        # Shield under OOT boards root
        oot_root = Path(self.test_dir) / "oot_sb_shield"
        sh_dir = oot_root / "boards" / "shields" / "my_shield"
        sh_dir.mkdir(parents=True)
        (sh_dir / "shield.yml").write_text("shield:\n  name: my_shield\n")
        sh_conf = sh_dir / "my_shield.conf"
        sh_conf.write_text("CONFIG_SHIELD_OPT=y\n")

        # Helper app and parent sysbuild app
        helper_app = Path(self.test_dir) / "apps" / "cm52"
        helper_app.mkdir(parents=True)
        (helper_app / "prj.conf").write_text("CONFIG_HELPER_DEFAULT_PRJ=y\n")

        parent_app = Path(self.test_dir) / "apps" / "main"
        sb_img_dir = parent_app / "sysbuild" / "cm52"
        sb_img_boards = sb_img_dir / "boards"
        sb_img_boards.mkdir(parents=True)
        sb_prj = sb_img_dir / "prj.conf"
        sb_prj.write_text("CONFIG_SB_IMG_PRJ=y\n")
        sb_board_conf = sb_img_boards / "ref_dk.conf"
        sb_board_conf.write_text("CONFIG_SB_IMG_BOARD=y\n")
        sb_extra_conf = parent_app / "sysbuild" / "cm52.conf"
        sb_extra_conf.write_text("CONFIG_SB_EXTRA=y\n")

        args = MagicMock()
        args.board = "ref_dk"
        args.app_dir = str(helper_app)
        args.app_name = "cm52"
        args.helper_name = "cm52"
        args.sysbuild_app_dir = str(parent_app)
        args.zephyr_base = str(self.zephyr_base)
        args.shields = ["my_shield"]
        args.oot_dts_roots = [str(oot_root)]
        args.modules = []
        args.dtc_overlays = []

        tracker = kconfig_utils.InputRecorder()
        with patch.dict(
            os.environ,
            {"BOARD": "ref_dk", "BOARD_QUALIFIERS": "", "BOARD_REVISION": ""},
            clear=False,
        ):
            # 1. Kconfig fragment ordering: sysbuild/<image>/prj.conf replaces
            # helper_app/prj.conf and precedes board_app, board, shield, and sysbuild/<image>.conf.
            confs = kconfig_gen_values.get_conf_files(
                args, str(board_dir), tracker=tracker
            )
            self.assertEqual(
                confs,
                [
                    str(board_dir / "ref_dk_defconfig"),
                    str(sb_prj),
                    str(board_dir / "cm52.conf"),
                    str(sb_board_conf),
                    str(sh_conf.resolve()),
                    str(sb_extra_conf),
                ],
            )
            self.assertNotIn(str(helper_app / "prj.conf"), confs)

            # 2. DTS overlay precedence with APPLICATION_CONFIG_DIR = sysbuild/cm52:
            # 2a. Only app.overlay exists -> used as fallback.
            sb_app_ov = sb_img_dir / "app.overlay"
            sb_app_ov.write_text('/ { from_app_overlay {}; };\n')
            ovs_fallback = kconfig_gen_values.discover_overlays(
                str(helper_app),
                "ref_dk",
                "",
                "",
                str(board_dir),
                "cm52",
                tracker=tracker,
                sysbuild_app_dir=str(parent_app),
                zephyr_base=str(self.zephyr_base),
                helper_name="cm52",
            )
            self.assertEqual(ovs_fallback, [str(sb_app_ov)])

            # 2b. Adding sysbuild/cm52/boards/ref_dk.overlay suppresses app.overlay.
            sb_board_ov = sb_img_boards / "ref_dk.overlay"
            sb_board_ov.write_text('/ { from_board_overlay {}; };\n')
            ovs_board = kconfig_gen_values.discover_overlays(
                str(helper_app),
                "ref_dk",
                "",
                "",
                str(board_dir),
                "cm52",
                tracker=tracker,
                sysbuild_app_dir=str(parent_app),
                zephyr_base=str(self.zephyr_base),
                helper_name="cm52",
            )
            self.assertEqual(ovs_board, [str(sb_board_ov)])
            self.assertNotIn(str(sb_app_ov), ovs_board)

            # 2c. Adding sysbuild/cm52.overlay applies after boards/ref_dk.overlay
            # and still suppresses app.overlay.
            sb_extra_ov = parent_app / "sysbuild" / "cm52.overlay"
            sb_extra_ov.write_text('/ { from_sb_extra_overlay {}; };\n')
            ovs_extra = kconfig_gen_values.discover_overlays(
                str(helper_app),
                "ref_dk",
                "",
                "",
                str(board_dir),
                "cm52",
                tracker=tracker,
                sysbuild_app_dir=str(parent_app),
                zephyr_base=str(self.zephyr_base),
                helper_name="cm52",
            )
            self.assertEqual(ovs_extra, [str(sb_board_ov), str(sb_extra_ov)])
            self.assertNotIn(str(sb_app_ov), ovs_extra)

            # 2d. Removing board overlay leaves sysbuild/cm52.overlay suppressing app.overlay.
            sb_board_ov.unlink()
            ovs_extra_only = kconfig_gen_values.discover_overlays(
                str(helper_app),
                "ref_dk",
                "",
                "",
                str(board_dir),
                "cm52",
                tracker=tracker,
                sysbuild_app_dir=str(parent_app),
                zephyr_base=str(self.zephyr_base),
                helper_name="cm52",
            )
            self.assertEqual(ovs_extra_only, [str(sb_extra_ov)])
            self.assertNotIn(str(sb_app_ov), ovs_extra_only)

            # 2e. Without sysbuild/cm52/prj.conf (config_dir != sb_img_dir),
            # boards/ref_dk.overlay + sysbuild/cm52.overlay still suppress app.overlay.
            sb_prj.unlink()
            sb_board_ov.write_text('/ { from_board_overlay {}; };\n')
            ovs_no_prj_board = kconfig_gen_values.discover_overlays(
                str(helper_app),
                "ref_dk",
                "",
                "",
                str(board_dir),
                "cm52",
                tracker=tracker,
                sysbuild_app_dir=str(parent_app),
                zephyr_base=str(self.zephyr_base),
                helper_name="cm52",
            )
            self.assertEqual(ovs_no_prj_board, [str(sb_board_ov), str(sb_extra_ov)])
            self.assertNotIn(str(sb_app_ov), ovs_no_prj_board)

            # 2f. Without sysbuild/cm52/prj.conf and without board/extra overlays,
            # sysbuild/cm52/app.overlay is used as fallback (and shadows helper app.overlay).
            sb_board_ov.unlink()
            sb_extra_ov.unlink()
            (helper_app / "app.overlay").write_text('/ { from_helper_app {}; };\n')
            ovs_no_prj_fallback = kconfig_gen_values.discover_overlays(
                str(helper_app),
                "ref_dk",
                "",
                "",
                str(board_dir),
                "cm52",
                tracker=tracker,
                sysbuild_app_dir=str(parent_app),
                zephyr_base=str(self.zephyr_base),
                helper_name="cm52",
            )
            self.assertEqual(ovs_no_prj_fallback, [str(sb_app_ov)])

    def test_compute_mcuboot_footer_sizes_ram_load_and_swap_move(self):
        nvm_dev = MagicMock()
        nvm_dev.compats = ["soc-nv-flash"]
        erase_prop = MagicMock(val=4096)
        write_prop = MagicMock(val=32)
        nvm_dev.props = {
            "erase-block-size": erase_prop,
            "write-block-size": write_prop,
        }

        partitions = MagicMock()
        partitions.compats = ["fixed-partitions"]
        partitions.parent = nvm_dev

        slot0 = MagicMock()
        slot0.compats = []
        slot0.parent = partitions
        slot0.regs = [MagicMock(size=8 * 1024 * 1024)]

        slot1 = MagicMock()
        slot1.compats = []
        slot1.parent = partitions
        slot1.regs = [MagicMock(size=8 * 1024 * 1024)]

        edt = MagicMock()
        edt.label2node = {
            "slot0_partition": slot0,
            "slot1_partition": slot1,
        }

        def make_sb_kconf(true_syms):
            sb = MagicMock()
            sb.syms = {
                name: MagicMock(str_value="y") for name in true_syms
            }
            return sb

        # RAM_LOAD_WITH_REVERT + RSA-2048 + write_size=32:
        # magic=32, swap_data=128 -> upgrade=160 (0xa0); + tlv=336 -> 496 (0x1f0)
        sb_ram = make_sb_kconf([
            "BOOTLOADER_MCUBOOT",
            "MCUBOOT_MODE_RAM_LOAD_WITH_REVERT",
            "BOOT_SIGNATURE_TYPE_RSA",
        ])
        self.assertEqual(
            kconfig_gen_values.compute_mcuboot_footer_sizes(sb_ram, edt),
            (0x1F0, 0xA0),
        )
        self.assertEqual(
            kconfig_gen_values._compute_mcuboot_min_sectors(edt),
            2048,
        )

        # SWAP_USING_MOVE + ECDSA-P256 + write_size=8, erase_size=4096, 64 KiB slots (16 sectors):
        # magic=16, swap_data=32, status=16*24=384 -> trailer=432 -> align_up(432, 4096)=4096
        # required = 4096 + 150 + 4096 = 8342; upgrade = 4096 + 4096 = 8192
        write_prop.val = 8
        slot0.regs = [MagicMock(size=64 * 1024)]
        slot1.regs = [MagicMock(size=64 * 1024)]
        sb_move = make_sb_kconf([
            "BOOTLOADER_MCUBOOT",
            "MCUBOOT_MODE_SWAP_USING_MOVE",
            "BOOT_SIGNATURE_TYPE_ECDSA_P256",
        ])
        self.assertEqual(
            kconfig_gen_values.compute_mcuboot_footer_sizes(sb_move, edt),
            (8342, 8192),
        )


class TestMcubootFooterEdgeCases(unittest.TestCase):
    def _make_sb_kconf(self, enabled_syms):
        class _FakeSym:
            def __init__(self, v):
                self.str_value = v

        class _FakeKconf:
            def __init__(self, syms):
                self.syms = {k: _FakeSym("y") for k in syms}

        return _FakeKconf(enabled_syms)

    def _make_edt(self, slot_size=0x100000, erase_size=None, write_size=8):
        import types

        props = {}
        if erase_size is not None:
            props["erase-block-size"] = types.SimpleNamespace(val=erase_size)
        if write_size is not None:
            props["write-block-size"] = types.SimpleNamespace(val=write_size)
        nvm = types.SimpleNamespace(compats=("soc-nv-flash",), props=props, parent=None)
        parts = types.SimpleNamespace(compats=("fixed-partitions",), props={}, parent=nvm)
        slot0 = types.SimpleNamespace(
            regs=(types.SimpleNamespace(size=slot_size),), parent=parts
        )
        slot1 = types.SimpleNamespace(
            regs=(types.SimpleNamespace(size=slot_size),), parent=parts
        )
        return types.SimpleNamespace(
            label2node={"slot0_partition": slot0, "slot1_partition": slot1}
        )

    def test_rsa_3072_and_auto_fallback_and_inline_comments(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            mod_bz = Path(tmpdir, "mcuboot_mod", "boot", "zephyr")
            (mod_bz / "boards").mkdir(parents=True)
            (mod_bz / "prj.conf").write_text("", encoding="utf-8")
            (mod_bz / "boards" / "my_board.conf").write_text(
                "CONFIG_BOOT_MAX_IMG_SECTORS_AUTO=n # manual override\n"
                "CONFIG_BOOT_MAX_IMG_SECTORS=512 # 2MB / 4KB\n"
                "CONFIG_BOOT_SIGNATURE_TYPE_RSA_LEN=3072 # RSA-3072\n",
                encoding="utf-8",
            )
            tracker = kconfig_utils.InputRecorder()
            auto, sectors, enctlv, rsa_len = kconfig_gen_values._read_mcuboot_conf_overrides(
                "",
                "",
                "my_board",
                "",
                "",
                modules=[str(Path(tmpdir, "mcuboot_mod"))],
                tracker=tracker,
            )
            self.assertFalse(auto)
            self.assertEqual(sectors, 512)
            self.assertFalse(enctlv)
            self.assertEqual(rsa_len, 3072)

            sb = self._make_sb_kconf([
                "BOOTLOADER_MCUBOOT",
                "MCUBOOT_MODE_RAM_LOAD_WITH_REVERT",
                "BOOT_SIGNATURE_TYPE_RSA",
            ])
            edt_no_erase = self._make_edt(erase_size=None, write_size=8)
            rom_2048, _ = kconfig_gen_values.compute_mcuboot_footer_sizes(
                sb, edt_no_erase, rsa_len=2048
            )
            rom_3072, _ = kconfig_gen_values.compute_mcuboot_footer_sizes(
                sb, edt_no_erase, rsa_len=3072
            )
            self.assertEqual(rom_3072 - rom_2048, 128)

            # When max_sectors_auto=True and slot_min_sectors==0, stale max_img_sectors is ignored (uses 128)
            sb_swap = self._make_sb_kconf([
                "BOOTLOADER_MCUBOOT",
                "MCUBOOT_MODE_SWAP_SCRATCH",
                "BOOT_SIGNATURE_TYPE_RSA",
            ])
            rom_auto, _ = kconfig_gen_values.compute_mcuboot_footer_sizes(
                sb_swap, edt_no_erase, max_sectors_auto=True, max_img_sectors=2048
            )
            rom_128, _ = kconfig_gen_values.compute_mcuboot_footer_sizes(
                sb_swap, edt_no_erase, max_sectors_auto=False, max_img_sectors=128
            )
            self.assertEqual(rom_auto, rom_128)

            # swap_save_enctlv ignored on SINGLE_APP
            sb_single = self._make_sb_kconf([
                "BOOTLOADER_MCUBOOT",
                "MCUBOOT_MODE_SINGLE_APP",
                "BOOT_SIGNATURE_TYPE_RSA",
                "BOOT_ENCRYPTION",
            ])
            self.assertEqual(
                kconfig_gen_values.compute_mcuboot_footer_sizes(
                    sb_single, edt_no_erase, swap_save_enctlv=True
                ),
                kconfig_gen_values.compute_mcuboot_footer_sizes(
                    sb_single, edt_no_erase, swap_save_enctlv=False
                ),
            )

    def test_mcuboot_conf_overrides_tracks_negative_modules_and_reads_yml_and_sysbuild_conf(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            zephyr_base = tmp / "zephyr"
            (zephyr_base / "share" / "sysbuild").mkdir(parents=True)
            (zephyr_base / "share" / "sysbuild" / "Kconfig").write_text(
                'config BOOTLOADER_MCUBOOT\n\tbool "MCUboot"\n'
                'config MCUBOOT_MODE_SWAP_SCRATCH\n\tbool "Swap scratch"\n'
                'config BOOT_SIGNATURE_TYPE_RSA\n\tbool "RSA"\n'
                'config BOOT_ENCRYPTION\n\tbool "Enc"\n',
                encoding="utf-8",
            )
            mod_other = tmp / "other_mod"
            mod_other.mkdir()
            mod_mcuboot = tmp / "mcuboot_mod"
            (mod_mcuboot / "boot" / "zephyr").mkdir(parents=True)
            (mod_mcuboot / "boot" / "zephyr" / "prj.conf").write_text(
                "CONFIG_BOOT_MAX_IMG_SECTORS_AUTO=y\n", encoding="utf-8"
            )

            app_dir = tmp / "my_app"
            (app_dir / "boards").mkdir(parents=True)
            (app_dir / "boot_base.conf").write_text(
                "CONFIG_BOOT_MAX_IMG_SECTORS_AUTO=n\n"
                "CONFIG_BOOT_MAX_IMG_SECTORS=256\n",
                encoding="utf-8",
            )
            (app_dir / "boot_board.conf").write_text(
                "CONFIG_BOOT_MAX_IMG_SECTORS_AUTO=n\n"
                "CONFIG_BOOT_MAX_IMG_SECTORS=64\n"
                "CONFIG_BOOT_SIGNATURE_TYPE_RSA_LEN=3072\n",
                encoding="utf-8",
            )
            (app_dir / "sysbuild.yml").write_text(
                "helpers:\n"
                "  mcuboot:\n"
                '    target: "@mcuboot//boot/zephyr:mcuboot"\n'
                "    conf_fragments:\n"
                "      - boot_base.conf\n",
                encoding="utf-8",
            )
            (app_dir / "boards" / "my_board.sysbuild.yml").write_text(
                "helpers:\n"
                "  mcuboot:\n"
                '    target: "@mcuboot//boot/zephyr:mcuboot"\n'
                "    conf_fragments:\n"
                "      - boot_board.conf\n",
                encoding="utf-8",
            )
            (app_dir / "sysbuild.conf").write_text(
                "SB_CONFIG_BOOTLOADER_MCUBOOT=y\n"
                "SB_CONFIG_MCUBOOT_MODE_SWAP_SCRATCH=y\n"
                "SB_CONFIG_BOOT_SIGNATURE_TYPE_RSA=y\n"
                "SB_CONFIG_BOOT_ENCRYPTION=y\n"
                "mcuboot_CONFIG_BOOT_SWAP_SAVE_ENCTLV=y\n",
                encoding="utf-8",
            )

            board_dir = tmp / "board"
            board_dir.mkdir()
            out_dir = tmp / "out"
            out_dir.mkdir()
            args = MagicMock()
            args.app_dir = str(app_dir)
            args.app_name = "my_app"
            args.helper_name = ""
            args.sysbuild_app_dir = None
            args.modules = [str(mod_other), str(mod_mcuboot)]
            args.forced_conf_fragments = []

            edt = self._make_edt(slot_size=0x100000, erase_size=4096, write_size=8)
            tracker = kconfig_utils.InputRecorder()
            footer_out = {}
            sb = self._make_sb_kconf([
                "BOOTLOADER_MCUBOOT",
                "MCUBOOT_MODE_SWAP_SCRATCH",
                "BOOT_SIGNATURE_TYPE_RSA",
                "BOOT_ENCRYPTION",
            ])
            sb.kconfig_filenames = []
            sb.load_config = MagicMock()
            sb.syms["BOOTLOADER_MCUBOOT"].set_value = MagicMock()
            fake_kconfiglib = MagicMock()
            fake_kconfiglib.Kconfig.return_value = sb
            with patch.dict(sys.modules, {"kconfiglib": fake_kconfiglib}), patch.dict(
                os.environ,
                {
                    "BOARD": "my_board",
                    "BOARD_QUALIFIERS": "",
                    "BOARD_REVISION": "",
                    "srctree": str(zephyr_base),
                },
                clear=False,
            ):
                kconfig_gen_values.generate_sysbuild_forced_config(
                    str(zephyr_base),
                    args,
                    str(out_dir),
                    str(board_dir),
                    tracker=tracker,
                    edt=edt,
                    mcuboot_footer_out=footer_out,
                )

            # Negative lookup on earlier module's boot/zephyr/prj.conf is tracked
            self.assertIn(
                os.path.realpath(str(mod_other / "boot" / "zephyr" / "prj.conf")),
                tracker.files,
            )
            # Board-specific sysbuild.yml conf_fragments (64 sectors, RSA-3072)
            # + sysbuild.conf mcuboot_CONFIG_BOOT_SWAP_SAVE_ENCTLV=y were applied
            expected = kconfig_gen_values.compute_mcuboot_footer_sizes(
                sb,
                edt,
                max_sectors_auto=False,
                max_img_sectors=64,
                swap_save_enctlv=True,
                rsa_len=3072,
            )
            self.assertEqual(
                (footer_out["rom_end_offset"], footer_out["update_footer_size"]),
                expected,
            )

    def test_filter_visible_hex_overrides_respects_symbol_visibility(self):
        import types

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            zephyr_base = tmp / "zephyr"
            (zephyr_base / "scripts" / "kconfig").mkdir(parents=True)
            kconfig_file = tmp / "Kconfig"
            kconfig_file.write_text("# dummy\n", encoding="utf-8")
            conf_no_img = tmp / "no_img.conf"
            conf_no_img.write_text("# CONFIG_IMG_MANAGER is not set\n", encoding="utf-8")
            conf_with_img = tmp / "with_img.conf"
            conf_with_img.write_text("CONFIG_IMG_MANAGER=y\n", encoding="utf-8")

            class _FakeProbeKconf:
                def __init__(self, *_args, **_kwargs):
                    self.syms = {
                        "ROM_END_OFFSET": types.SimpleNamespace(visibility=2),
                        "MCUBOOT_UPDATE_FOOTER_SIZE": types.SimpleNamespace(visibility=0),
                    }

                def load_config(self, cfg_path, replace=True):
                    if "CONFIG_IMG_MANAGER=y" in Path(cfg_path).read_text(encoding="utf-8"):
                        self.syms["MCUBOOT_UPDATE_FOOTER_SIZE"].visibility = 2

            fake_kconfiglib = types.SimpleNamespace(Kconfig=_FakeProbeKconf)
            fake_kconfigfunctions = types.SimpleNamespace(edt=None, edtlib=None)
            overrides = {"ROM_END_OFFSET": 0x1F0, "MCUBOOT_UPDATE_FOOTER_SIZE": 0xA0}
            with patch.dict(
                sys.modules,
                {
                    "kconfiglib": fake_kconfiglib,
                    "kconfigfunctions": fake_kconfigfunctions,
                },
            ):
                vis_no_img = kconfig_gen_values._filter_visible_hex_overrides(
                    str(zephyr_base), str(kconfig_file), [str(conf_no_img)], overrides
                )
                vis_with_img = kconfig_gen_values._filter_visible_hex_overrides(
                    str(zephyr_base), str(kconfig_file), [str(conf_with_img)], overrides
                )
            self.assertEqual(vis_no_img, {"ROM_END_OFFSET": 0x1F0})
            self.assertEqual(vis_with_img, overrides)

            # Root-package //:file labels resolve under the workspace root without a leading slash.
            (tmp / "MODULE.bazel").write_text("", encoding="utf-8")
            sub_app = tmp / "apps" / "main"
            sub_app.mkdir(parents=True)
            self.assertEqual(
                kconfig_gen_values._resolve_sysbuild_yml_path(
                    str(sub_app), "//:root_boot.conf"
                ),
                str(tmp / "root_boot.conf"),
            )


if __name__ == '__main__':
    unittest.main()
