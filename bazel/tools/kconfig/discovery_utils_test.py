# SPDX-FileCopyrightText: Copyright 2026 The Pigweed Authors
# SPDX-License-Identifier: Apache-2.0

import unittest
import os
import tempfile
import shutil
import sys

# Import the script to test
sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))
import discovery_utils

class TestDiscoveryUtils(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.app_path = os.path.join(self.test_dir, "app")
        os.makedirs(self.app_path)
        self.boards_dir = os.path.join(self.app_path, "boards")

    def tearDown(self):
        shutil.rmtree(self.test_dir)

    def _module(self, yml):
        root = os.path.join(self.test_dir, "mod")
        os.makedirs(os.path.join(root, "zephyr"))
        if yml is not None:
            with open(os.path.join(root, "zephyr", "module.yml"), "w") as f:
                f.write(yml)
        return root

    def test_module_hw_roots_declared_roots_resolve_absolute(self):
        root = self._module("build:\n  settings:\n    soc_root: .\n    board_root: hw\n")
        self.assertEqual(
            discovery_utils.module_hw_roots(root),
            {"soc_root": root, "board_root": os.path.join(root, "hw")},
        )

    def test_module_hw_roots_without_settings_adds_no_hardware(self):
        # hal_nordic / slim sdk-nrf shape: kconfig only, so its soc/ must not be scanned.
        root = self._module("name: nrf\nbuild:\n  kconfig: Kconfig.ftlp\n")
        os.makedirs(os.path.join(root, "soc", "nordic"))
        self.assertEqual(discovery_utils.module_hw_roots(root), {})

    def test_module_hw_roots_missing_module_yml(self):
        self.assertEqual(discovery_utils.module_hw_roots(self._module(None)), {})

    def test_module_hw_roots_malformed_yaml_declares_nothing(self):
        self.assertEqual(discovery_utils.module_hw_roots(self._module("build: [unclosed\n")), {})

    def test_module_hw_roots_ignores_non_hw_settings(self):
        root = self._module("build:\n  settings:\n    dts_root: .\n    snippet_root: .\n")
        self.assertEqual(discovery_utils.module_hw_roots(root), {})

    def test_check_filesystem_overrides_no_boards_dir(self):
        self.assertFalse(discovery_utils.check_filesystem_overrides(self.app_path, "board1"))

    def test_check_filesystem_overrides_empty_boards_dir(self):
        os.makedirs(self.boards_dir)
        self.assertFalse(discovery_utils.check_filesystem_overrides(self.app_path, "board1"))

    def test_check_filesystem_overrides_match_conf(self):
        os.makedirs(self.boards_dir)
        with open(os.path.join(self.boards_dir, "board1.conf"), 'w') as f:
            f.write("")
        self.assertTrue(discovery_utils.check_filesystem_overrides(self.app_path, "board1"))

    def test_check_filesystem_overrides_match_overlay(self):
        os.makedirs(self.boards_dir)
        with open(os.path.join(self.boards_dir, "board1.overlay"), 'w') as f:
            f.write("")
        self.assertTrue(discovery_utils.check_filesystem_overrides(self.app_path, "board1"))

    def test_check_filesystem_overrides_match_with_qualifier(self):
        os.makedirs(self.boards_dir)
        with open(os.path.join(self.boards_dir, "board1_qual.conf"), 'w') as f:
            f.write("")
        self.assertTrue(discovery_utils.check_filesystem_overrides(self.app_path, "board1/qual"))

    def test_check_filesystem_overrides_match_fallback(self):
        os.makedirs(self.boards_dir)
        with open(os.path.join(self.boards_dir, "board1.conf"), 'w') as f:
            f.write("")
        self.assertTrue(discovery_utils.check_filesystem_overrides(self.app_path, "board1/qual"))

    def test_check_filesystem_overrides_no_match_with_qualifier(self):
        os.makedirs(self.boards_dir)
        with open(os.path.join(self.boards_dir, "board2.conf"), 'w') as f:
            f.write("")
        self.assertFalse(discovery_utils.check_filesystem_overrides(self.app_path, "board1/qual"))

    def test_check_filesystem_overrides_match_qemu_xtensa(self):
        os.makedirs(self.boards_dir)
        with open(os.path.join(self.boards_dir, "qemu_xtensa_dc233c.conf"), 'w') as f:
            f.write("")
        self.assertTrue(discovery_utils.check_filesystem_overrides(self.app_path, "qemu_xtensa/dc233c"))

    def test_check_filesystem_overrides_match_nested_qualifier(self):
        os.makedirs(self.boards_dir)
        with open(os.path.join(self.boards_dir, "rpi_pico2_rp2350_m33.conf"), 'w') as f:
            f.write("")
        self.assertTrue(discovery_utils.check_filesystem_overrides(self.app_path, "rpi_pico2/rp2350/m33"))

    def test_parse_board_id(self):
        self.assertEqual(discovery_utils.parse_board_id("nrf52833dk"), ("nrf52833dk", "", ""))
        self.assertEqual(discovery_utils.parse_board_id("nrf52833dk/nrf52833"), ("nrf52833dk", "nrf52833", ""))
        self.assertEqual(discovery_utils.parse_board_id("nrf52833dk@0.7.0"), ("nrf52833dk", "", "0.7.0"))
        self.assertEqual(discovery_utils.parse_board_id("nrf52833dk/nrf52833@0.7.0"), ("nrf52833dk", "nrf52833", "0.7.0"))
        self.assertEqual(discovery_utils.parse_board_id("nrf52833dk@0.7.0/nrf52833"), ("nrf52833dk", "nrf52833", "0.7.0"))

    def test_get_app_board_override_candidates(self):
        cands = discovery_utils.get_app_board_override_candidates("board1", "qual1", "1.0.0", "conf")
        self.assertEqual(
            cands,
            [
                "board1.conf",
                "board1_qual1.conf",
                "board1_1_0_0.conf",
                "board1@1.0.0.conf",
                "board1_qual1_1_0_0.conf",
                "board1_qual1@1.0.0.conf",
            ],
        )

    def test_get_app_board_override_candidates_multi_segment(self):
        cands = discovery_utils.get_app_board_override_candidates("nrf5340dk", "nrf5340/cpuapp", "", "defconfig")
        self.assertEqual(
            cands,
            [
                "nrf5340dk.defconfig",
                "nrf5340dk_nrf5340.defconfig",
                "nrf5340dk_nrf5340_cpuapp.defconfig",
            ],
        )

    def test_check_filesystem_overrides_match_revision(self):
        os.makedirs(self.boards_dir)
        with open(os.path.join(self.boards_dir, "nrf52833dk@0.7.0.conf"), 'w') as f:
            f.write("")
        self.assertTrue(discovery_utils.check_filesystem_overrides(self.app_path, "nrf52833dk/nrf52833@0.7.0"))

    def test_get_board_revision_defconfig_candidates(self):
        board_dir = os.path.join(self.test_dir, "board")
        self.assertEqual(
            discovery_utils.get_board_revision_defconfig_candidates(board_dir, "board1", "/soc/cpu", "1.0.0"),
            [
                os.path.join(board_dir, "revisions", "1_0_0_defconfig"),
                os.path.join(board_dir, "revisions", "1.0.0_defconfig"),
                os.path.join(board_dir, "board1_1_0_0_defconfig"),
                os.path.join(board_dir, "revisions", "1_0_0.conf"),
                os.path.join(board_dir, "revisions", "1.0.0.conf"),
                os.path.join(board_dir, "board1_soc_cpu_1_0_0_defconfig"),
            ],
        )
        # A revision without dots names each revisions/ file once.
        self.assertEqual(
            discovery_utils.get_board_revision_defconfig_candidates(board_dir, "board1", "", "A"),
            [
                os.path.join(board_dir, "revisions", "A_defconfig"),
                os.path.join(board_dir, "board1_A_defconfig"),
                os.path.join(board_dir, "revisions", "A.conf"),
            ],
        )
        # Nothing is probed without a revision or a board dir.
        self.assertEqual(discovery_utils.get_board_revision_defconfig_candidates(board_dir, "board1", "soc", ""), [])
        self.assertEqual(discovery_utils.get_board_revision_defconfig_candidates("", "board1", "soc", "1.0.0"), [])

    def test_get_board_revision_defconfigs_returns_existing_candidates(self):
        board_dir = os.path.join(self.test_dir, "board")
        os.makedirs(os.path.join(board_dir, "revisions"))
        existing = [
            os.path.join(board_dir, "board1_soc_1_0_0_defconfig"),
            os.path.join(board_dir, "revisions", "1_0_0.conf"),
        ]
        for path in existing:
            open(path, "w").close()

        candidates = discovery_utils.get_board_revision_defconfig_candidates(board_dir, "board1", "soc", "1.0.0")
        self.assertEqual(
            discovery_utils.get_board_revision_defconfigs(board_dir, "board1", "soc", "1.0.0"),
            [c for c in candidates if c in existing],
        )
        self.assertEqual(
            discovery_utils.get_board_revision_defconfigs(board_dir, "board1", "soc", "1.0.0"),
            [existing[1], existing[0]],
        )

    def test_get_board_revision_overlay_candidates(self):
        board_dir = os.path.join(self.test_dir, "board")
        self.assertEqual(
            discovery_utils.get_board_revision_overlay_candidates(board_dir, "board1", "soc/cpu", "1.0.0"),
            [
                os.path.join(board_dir, "revisions", "1_0_0.overlay"),
                os.path.join(board_dir, "revisions", "1.0.0.overlay"),
                os.path.join(board_dir, "board1_1_0_0.overlay"),
                os.path.join(board_dir, "board1_soc_cpu_1_0_0.overlay"),
            ],
        )
        self.assertEqual(
            discovery_utils.get_board_revision_overlay_candidates(board_dir, "board1", "", "A"),
            [
                os.path.join(board_dir, "revisions", "A.overlay"),
                os.path.join(board_dir, "board1_A.overlay"),
            ],
        )
        self.assertEqual(discovery_utils.get_board_revision_overlay_candidates(board_dir, "board1", "soc", ""), [])

    def test_get_board_revision_overlays_returns_existing_candidates(self):
        board_dir = os.path.join(self.test_dir, "board")
        os.makedirs(os.path.join(board_dir, "revisions"))
        existing = [
            os.path.join(board_dir, "board1_1_0_0.overlay"),
            os.path.join(board_dir, "revisions", "1.0.0.overlay"),
        ]
        for path in existing:
            open(path, "w").close()

        self.assertEqual(
            discovery_utils.get_board_revision_overlays(board_dir, "board1", "", "1.0.0"),
            [existing[1], existing[0]],
        )

    def test_get_default_board_revision_boards_list_and_board_dict(self):
        b1 = os.path.join(self.test_dir, "b_list")
        os.makedirs(b1)
        with open(os.path.join(b1, "board.yml"), "w") as f:
            f.write(
                "boards:\n"
                "- name: other_board\n"
                "  revision:\n"
                "    default: revA\n"
                "- name: target_board\n"
                "  revision:\n"
                "    default: revC\n"
                "    revisions:\n"
                "      - name: revA\n"
                "      - name: revC\n"
            )
        self.assertEqual(
            discovery_utils.get_default_board_revision(b1, "target_board"),
            "revC",
        )

        b2 = os.path.join(self.test_dir, "b_single")
        os.makedirs(b2)
        with open(os.path.join(b2, "board.yaml"), "w") as f:
            f.write("board:\n  name: single\n  revision:\n    default: 1.0.0\n")
        self.assertEqual(
            discovery_utils.get_default_board_revision(b2, "single"),
            "1.0.0",
        )

    def test_discover_and_resolve_shields_and_candidates(self):
        zb = os.path.join(self.test_dir, "zephyr")
        ws_dir = os.path.join(zb, "boards", "shields", "waveshare_dsi_lcd")
        os.makedirs(
            os.path.join(ws_dir, "boards", "waveshare_13_3inch_dsi_lcd")
        )
        with open(os.path.join(ws_dir, "shield.yml"), "w") as f:
            f.write(
                "shields:\n"
                "  - name: waveshare_7inch_dsi_lcd_c\n"
                "  - name: waveshare_13_3inch_dsi_lcd\n"
            )
        open(os.path.join(ws_dir, "Kconfig.shield"), "w").close()
        ws_main_ov = os.path.join(ws_dir, "waveshare_13_3inch_dsi_lcd.overlay")
        ws_board_ov = os.path.join(
            ws_dir,
            "boards",
            "waveshare_13_3inch_dsi_lcd",
            "custom_dk_soc_a_cm85.overlay",
        )
        open(ws_main_ov, "w").close()
        open(ws_board_ov, "w").close()

        oot_root = os.path.join(self.test_dir, "oot_root")
        m2_dir = os.path.join(oot_root, "boards", "shields", "ext_m2_wifi_bt")
        os.makedirs(os.path.join(m2_dir, "boards", "ext_m2_wifi"))
        with open(os.path.join(m2_dir, "shield.yml"), "w") as f:
            f.write("shield:\n  name: ext_m2_wifi\n")
        m2_kshield = os.path.join(m2_dir, "Kconfig.shield")
        m2_kdef = os.path.join(m2_dir, "Kconfig.defconfig")
        m2_main_ov = os.path.join(m2_dir, "ext_m2_wifi.overlay")
        m2_board_ov = os.path.join(
            m2_dir, "boards", "ext_m2_wifi", "custom_dk_soc_a_cm85.overlay"
        )
        m2_conf = os.path.join(m2_dir, "ext_m2_wifi.conf")
        for p in (m2_kshield, m2_kdef, m2_main_ov, m2_board_ov, m2_conf):
            open(p, "w").close()

        # Legacy shield directory (no shield.yml, Kconfig.shield + *.overlay)
        leg_dir = os.path.join(oot_root, "boards", "shields", "legacy_sh")
        os.makedirs(leg_dir)
        open(os.path.join(leg_dir, "Kconfig.shield"), "w").close()
        open(os.path.join(leg_dir, "legacy_one.overlay"), "w").close()

        # OOT Kconfig discovery excludes zephyr_base shields and finds OOT shields
        oot_ks, oot_kd = discovery_utils.discover_oot_shield_kconfigs(
            zb, [oot_root, os.path.join(zb, "boards")], []
        )
        self.assertEqual(
            oot_ks,
            sorted([
                os.path.abspath(m2_kshield),
                os.path.abspath(os.path.join(leg_dir, "Kconfig.shield")),
            ]),
        )
        self.assertEqual(oot_kd, [os.path.abspath(m2_kdef)])

        # Empty shields list returns immediately
        self.assertEqual(
            discovery_utils.resolve_shields([], zb, [oot_root]), ([], [])
        )

        resolved, s_dirs = discovery_utils.resolve_shields(
            ["waveshare_13_3inch_dsi_lcd", "ext_m2_wifi", "legacy_one"],
            zb,
            [oot_root],
        )
        self.assertEqual(
            resolved,
            [
                ("waveshare_13_3inch_dsi_lcd", os.path.abspath(ws_dir)),
                ("ext_m2_wifi", os.path.abspath(m2_dir)),
                ("legacy_one", os.path.abspath(leg_dir)),
            ],
        )
        self.assertEqual(
            s_dirs,
            [
                os.path.abspath(ws_dir),
                os.path.abspath(m2_dir),
                os.path.abspath(leg_dir),
            ],
        )

        overlays = discovery_utils.get_shield_overlays(
            resolved[:2], "custom_dk", "soc_a/cm85", "revC"
        )
        self.assertEqual(
            overlays,
            [
                os.path.abspath(ws_main_ov),
                os.path.abspath(ws_board_ov),
                os.path.abspath(m2_main_ov),
                os.path.abspath(m2_board_ov),
            ],
        )
        confs = discovery_utils.get_shield_confs(
            resolved[:2], "custom_dk", "soc_a/cm85", "revC"
        )
        self.assertEqual(confs, [os.path.abspath(m2_conf)])

        with self.assertRaises(RuntimeError):
            discovery_utils.resolve_shields(["nonexistent_shield"], zb, [oot_root])


    def test_shield_board_candidates_short_and_non_cumulative(self):
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmpdir:
            sdir = os.path.join(tmpdir, "boards", "shields", "nrf7002eb2")
            os.makedirs(os.path.join(sdir, "boards"))
            Path(sdir, "shield.yml").write_text("shield:\n  name: nrf7002eb2\n", encoding="utf-8")
            cpuapp_ov = os.path.join(sdir, "boards", "nrf54l15dk_nrf54l15_cpuapp.overlay")
            cpuapp_ns_ov = os.path.join(sdir, "boards", "nrf54l15dk_nrf54l15_cpuapp_ns.overlay")
            short_ov = os.path.join(sdir, "boards", "arduino_giga_r1_m7.overlay")
            for p in (cpuapp_ov, cpuapp_ns_ov, short_ov):
                Path(p).write_text("/* overlay */\n", encoding="utf-8")

            resolved, _ = discovery_utils.resolve_shields(["nrf7002eb2"], tmpdir)
            ns_overlays = discovery_utils.get_shield_overlays(
                resolved, "nrf54l15dk", "nrf54l15/cpuapp/ns"
            )
            self.assertEqual(ns_overlays, [cpuapp_ns_ov])

            short_overlays = discovery_utils.get_shield_overlays(
                resolved, "arduino_giga_r1", "stm32h747xx/m7"
            )
            self.assertEqual(short_overlays, [short_ov])


if __name__ == '__main__':
    unittest.main()
