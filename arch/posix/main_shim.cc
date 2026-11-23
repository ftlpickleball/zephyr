/*
 * SPDX-FileCopyrightText: Copyright 2024 The Pigweed Authors
 * SPDX-License-Identifier: Apache-2.0
 */

/*
 * Bridges Zephyr's POSIX/native_sim C zephyr_app_main() call to a C++
 * application's main().
 *
 * When CONFIG_ARCH_POSIX is enabled, Zephyr sources are compiled with
 * -Dmain=zephyr_app_main so they do not collide with the native simulator
 * runner's host main(int, char **). Because the identifier is no longer named
 * main, a C++ application's int main() is C++-mangled instead of receiving
 * implicit C linkage, while kernel/init.c calls unmangled zephyr_app_main.
 *
 * kernel/main_weak.c is excluded when CONFIG_ARCH_POSIX is enabled so its weak
 * C zephyr_app_main stub cannot shadow this weak C-to-C++ bridge when //kernel
 * is linked with --whole-archive (e.g. CONFIG_KERNEL_WHOLE_ARCHIVE=y):
 *   - C main: provides a strong unmangled zephyr_app_main, overriding
 *     zephyr_app_main_c_link.
 *   - C++ main: provides a strong mangled zephyr_app_main(...), called by
 *     zephyr_app_main_c_link.
 *   - No main: falls through to the weak zephyr_app_main(void) stub returning
 *     0, matching kernel/main_weak.c.
 */

__attribute__((weak)) int zephyr_app_main(void)
{
	return 0;
}

#if defined(CONFIG_BOOTARGS)
__attribute__((weak)) int zephyr_app_main(int argc, char **argv)
{
	(void)argc;
	(void)argv;
	return zephyr_app_main();
}

extern "C" {
__attribute__((weak)) int zephyr_app_main_c_link(int argc, char **argv) __asm__("zephyr_app_main");
}

extern "C" __attribute__((weak)) int zephyr_app_main_c_link(int argc, char **argv)
{
	return zephyr_app_main(argc, argv);
}
#else
extern "C" {
__attribute__((weak)) int zephyr_app_main_c_link(void) __asm__("zephyr_app_main");
}

extern "C" __attribute__((weak)) int zephyr_app_main_c_link(void)
{
	return zephyr_app_main();
}
#endif
