# ftlpickleball/zephyr: agent rules

Mirror of Pigweed's Bazel Zephyr fork plus FTLP fixes. Branches and sync: `FTLP.md`.

## Branches and PRs

- Branch off `ftlp/v4.4`; PR into `ftlp/v4.4`; Chris merges.
- Never push to `ftlp/v4.4` or `upstream/v4.4-branch`.
- Upstream syncs merge, never rebase: consumers pin `ftlp/v4.4` SHAs (`ftlp-source` `firmware/MODULE.bazel`, `xiao/MODULE.bazel`).
- Sync branches: `sync/upstream-<YYYY-MM>`.
- Consumer repins ride the `ftlp-source` PR that needs them, after the fork PR merges.

## Commits

- Conventional commits: `<type>(<scope>): <description>`, imperative, lowercase.
- AI commits: `--author="Claude <claude@anthropic.com>"`.

## Vendor SDKs (Nordic nrfxlib, sdk-nrf, sdk-edge-ai; ST lsm6dsk320x-pid)

- Pins live between `# BEGIN vendor_sdk` / `# END vendor_sdk` in `MODULE.bazel`; move them only with `bazel run //scripts/ftlp:vendor_sync -- sync ...`, then `-- check`. Never hand-edit.
- `sync` refuses an NCS tag whose Zephyr major.minor differs from `VERSION`: stop and report.
- Change Nordic code with `modules/nordic_sdk/*.patch`; never edit vendored files.
- A fix upstream also needs: report it upstream.
- Read vendor source from git checkouts, never the Bazel cache.
