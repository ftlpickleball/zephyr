# SPDX-FileCopyrightText: Copyright 2026 The Pigweed Authors
# SPDX-License-Identifier: Apache-2.0

"""Analysis tests for zephyr_check_init_priorities validation action."""

load("@bazel_skylib//lib:unittest.bzl", "analysistest", "asserts")
load("//bazel:cc.bzl", "zephyr_check_init_priorities")

def _enabled_test_impl(ctx):
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    actions = analysistest.target_actions(env)

    check_actions = [a for a in actions if a.mnemonic == "ZephyrCheckInitPriorities"]
    asserts.equals(env, 1, len(check_actions))

    argv = check_actions[0].argv
    elf_args = [a for a in argv if a.startswith("--elf-file=")]
    edt_args = [a for a in argv if a.startswith("--edt-pickle=")]
    out_args = [a for a in argv if a.startswith("--output=")]
    asserts.equals(env, 1, len(elf_args))
    asserts.equals(env, 1, len(edt_args))
    asserts.equals(env, 1, len(out_args))
    asserts.true(env, edt_args[0].startswith("--edt-pickle=../"))

    validation_files = target[OutputGroupInfo]._validation.to_list()
    asserts.equals(env, 1, len(validation_files))
    asserts.true(env, validation_files[0].basename.endswith(".ok"))

    return analysistest.end(env)

def _disabled_test_impl(ctx):
    env = analysistest.begin(ctx)
    target = analysistest.target_under_test(env)
    actions = analysistest.target_actions(env)

    check_actions = [a for a in actions if a.mnemonic == "ZephyrCheckInitPriorities"]
    asserts.equals(env, 0, len(check_actions))

    validation_files = target[OutputGroupInfo]._validation.to_list()
    asserts.equals(env, 1, len(validation_files))
    asserts.true(env, validation_files[0].basename.endswith(".ok"))

    return analysistest.end(env)

_enabled_test = analysistest.make(_enabled_test_impl)
_disabled_test = analysistest.make(_disabled_test_impl)

def check_init_priorities_test_suite(name = "check_init_priorities_test_suite"):
    native.genrule(
        name = "test_check_init_dummy_elf",
        outs = ["test_check_init_dummy.elf"],
        cmd = "touch $@",
        tags = ["manual"],
    )

    native.genrule(
        name = "test_check_init_dummy_edt",
        outs = ["test_check_init_dummy_edt.pickle"],
        cmd = "touch $@",
        tags = ["manual"],
    )

    native.genrule(
        name = "test_check_init_empty_h",
        outs = ["empty.h"],
        cmd = "touch $@",
        tags = ["manual"],
    )

    zephyr_check_init_priorities(
        name = "test_check_init_enabled",
        elf = ":test_check_init_dummy_elf",
        edt_pickle = ":test_check_init_dummy_edt",
        enabled = True,
        tags = ["manual"],
    )

    zephyr_check_init_priorities(
        name = "test_check_init_disabled",
        elf = ":test_check_init_dummy_elf",
        edt_pickle = ":test_check_init_dummy_edt",
        enabled = False,
        tags = ["manual"],
    )

    zephyr_check_init_priorities(
        name = "test_check_init_empty_edt",
        elf = ":test_check_init_dummy_elf",
        edt_pickle = ":test_check_init_empty_h",
        enabled = True,
        tags = ["manual"],
    )

    _enabled_test(
        name = "check_init_priorities_enabled_test",
        target_under_test = ":test_check_init_enabled",
    )

    _disabled_test(
        name = "check_init_priorities_disabled_test",
        target_under_test = ":test_check_init_disabled",
    )

    _disabled_test(
        name = "check_init_priorities_empty_edt_test",
        target_under_test = ":test_check_init_empty_edt",
    )

    native.test_suite(
        name = name,
        tests = [
            ":check_init_priorities_enabled_test",
            ":check_init_priorities_disabled_test",
            ":check_init_priorities_empty_edt_test",
        ],
    )
