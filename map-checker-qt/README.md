# Atrinik Qt map checker

This complete subtree remains GPL-2.0-or-later under [LICENSE](LICENSE),
including source, tests, configuration, `.ui` files, generated `ui_*.py` files,
launchers, and this documentation. PyQt5 and the downloaded Atrinik content
catalog retain their own dependency and distribution terms and are not
relicensed here.

The Qt map checker runs the authoritative Atrinik content identity catalog over
the complete authored repository before it scans a selected map or directory.
The catalog implementation is not copied into this repository: `catalog.lock.json`
pins the `atrinik/content` release tag, commit, source-archive URL, and SHA-256.

## Dependency setup

Install and verify the locked catalog package from this directory:

```sh
python3 dependencies.py sync
python3 dependencies.py verify
```

The installer accepts only the `tools/content_catalog` Python package, its
allowlisted released parser support modules, and the two schema inputs named by
`support_paths` in the lock. All are extracted from the same digest-pinned
archive; the catalog is imported as `tools.content_catalog` from the managed
`.dependencies/content_catalog` root. It rejects links, special files,
duplicate paths, traversal, size-limit violations, and digest mismatches, and
installs into ignored `.dependencies/`. The checker refuses to scan if the
dependency is absent, modified, or does not match the lock.

The release preflight requires Python 3.8 or newer and uses only the standard
library. It verifies the locked GitHub release is published, resolves the
locked tag to the locked commit, finds the exact uploaded archive, and checks
the locked download URL before focused tests run:

```sh
python3 release_preflight.py
```

Set `GITHUB_TOKEN` when running in automation to use the workflow's authenticated
GitHub API quota. The preflight does not replace the archive SHA-256 and
installed-package checks performed by `dependencies.py`.

## Headless validation

Validate identities across a complete `atrinik/content` checkout without a
focused legacy scan:

```sh
python3 map-checker.py --cli --catalog-only \
  --content-root /path/to/content
```

Diagnostics use the form `path:line:column: severity code: message`. The command
returns status 1 when catalog validation or dependency verification fails and 0
when the catalog is valid.

For a normal focused scan, provide the authored content root plus the collected
definition and map paths expected by the legacy checker:

```sh
python3 map-checker.py --cli \
  --content-root /path/to/content \
  --arch /path/to/runtime/lib \
  --regions /path/to/runtime/maps/regions.reg \
  --directory /path/to/runtime/maps
```

### Baselines for CI

Content has many existing findings, so CI compares a full scan against a
committed baseline and fails only on findings the baseline doesn't cover:

```sh
# Record the current findings (run once, and again after fixing findings).
python3 map-checker.py --content-root /path/to/content \
  --arch /path/to/runtime/lib \
  --regions /path/to/runtime/maps/regions.reg \
  --directory /path/to/runtime/maps \
  --write-baseline map-checker-baseline.json

# Fail (status 1) when the scan has findings missing from the baseline.
python3 map-checker.py ... --baseline map-checker-baseline.json
```

Both options imply `--cli` and purge the scan cache first, so every run is a
complete, repeatable scan. A finding is keyed by its file path (relative to
`--baseline-root`, which defaults to `--directory`), severity and description
without coordinates. Moving an object doesn't create a new finding, but adding
another copy of an existing problem to the same file does. `fixed` results are
ignored. Catalog diagnostics are never baselined, and a catalog failure
still returns status 1. An unreadable or unsupported baseline returns
status 2.

`--exclude DIR` (repeatable) skips every map under `DIR`, which is relative
to `--directory` unless absolute. Use it for test fixtures that are minimal
on purpose, such as content's `celestial-fixtures`, rather than baselining
their findings forever.

The repository-wide identity catalog always runs first, including when
`--map` or `--directory` narrows the focused scan. In the GUI, set
`path_dir_content` in `~/.map_checker.cfg`; catalog diagnostics appear in the
resource results with their source path, line, column, severity, code, and
message.

## Tests

From the tools repository root:

```sh
python3 -m unittest discover -s map-checker-qt/tests -v
python3 -W error -m compileall -q -f map-checker-qt
```
