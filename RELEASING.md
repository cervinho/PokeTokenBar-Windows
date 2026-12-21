# Windows versioning and releases

The package version lives in `src/poketokenbar_windows/__init__.py`. Packaging, client identifiers, the EXE Windows version resource, `build-info.json` and the UI build label derive from it. A build from the exact matching Windows tag displays `vX.Y.Z` in the footer and `vX.Y.Z · SHA` in About; every other build displays `vX.Y.Z-dev` in the footer and includes its short commit in About. The numeric EXE file version remains the four-part Windows form (for example, `1.0.0.0`), while its string version includes the build label.

- `v0.1.0` identifies the historical Qt Widgets snapshot at `3377ff1db3949fc7d997ae555d373f4c3f4343b6`. It aliases `bruno/ultima-fea-pero-estable-2026-09-01`; no new build or retrospective Release was made.
- Intermediate QML builds are identified by commit SHA.
- `v1.0.0` identifies the first formal QML release, at the final validated commit containing PR #13 and its release fixes. Later `1.x` versions describe this Windows QML line. They do not encode upstream version parity.
- This small experimental repository uses normal Releases and no separate prerelease channel. A Release is useful for a stable download URL, notes and a verifiable ZIP, not required for every development commit.

## First QML Release checklist (historical)

1. Review and merge the PR, update local `master`, and verify its HEAD matches `origin/master`. Set `__version__` to the release number **before** merging.
2. Resolve the local tag-name collision: this checkout has upstream's `v1.0.0` tag, while `origin` does not. Preserve upstream's ref under a namespaced local tag if needed, then remove only the local unnamespaced upstream tag. Do not alter upstream's remote tag.
3. Create and push the annotated Windows `v1.0.0` tag on the exact merged commit. Never move a published release tag.
4. Run the project tests and `scripts/build-exe.ps1` from that commit. Verify `build-info.json` contains the tag commit, `version: 1.0.0`, `release: true`, and `display_version: v1.0.0`; verify the EXE version properties match. Check the executable starts with a separate `PTB_STATE_DIR`.
5. ZIP the verified `PokeTokenBar-Windows` directory without rebuilding or changing its contents. Note its SHA-256 and include the checksum with the release notes.
6. Publish a **normal** GitHub Release for the existing tag, attach that exact ZIP and concise change/compatibility notes. GitHub's latest-Release API excludes prereleases and drafts; the app's update checker uses that endpoint.

For later releases, bump the one source version before merging and repeat the exact-tag build and verification. Review `UPSTREAM.md` for upstream progress independently.

## In-app Windows updates (v1.3.0 and later)

- Build from the exact release tag using `scripts/build-exe.ps1`. The bundle includes
  `PokeTokenBar-Windows.exe`, `PokeTokenBar-Updater.exe`, `_internal`, the build
  manifest. Stable release bundles must omit `Probar-en-paralelo.cmd`. The build
  script includes that launcher in development and test builds only. Check both
  the bundle and the ZIP before publishing; CI checks the bundle automatically.
  Existing releases and installations containing the launcher remain compatible
  with the in-app updater.
- ZIP the **contents** of the verified bundle (without an enclosing directory),
  named `PokeTokenBar-Windows-vX.Y.Z.zip`. Publish it to the normal Windows Release
  in `cervinho/PokeTokenBar-Windows`. Verify that the Release API reports the
  uploaded asset's exact size and `sha256:` digest, and compare the digest with
  the local archive. Publish the separate checksum file as usual.
- The application checks that the asset belongs to that normal Release via HTTPS,
  verifies its size and SHA-256 from GitHub, validates its Windows ZIP layout and
  tagged build manifest before shutdown. The independent updater verifies the ZIP
  again and extracts it once while displaying its own progress window. A missing digest or
  unsupported installation leaves the manual Release link available.
- The independent updater retains the whole previous program directory until the
  candidate reports that its QML window rendered, its startup services initialized,
  and its event loop remains responsive. Gameplay and usage refreshes stay paused
  until the updater commits that startup.
  It creates a permanent, byte-verified backup of the save, local data and settings
  before replacing files. The ordinary save and cache directories and Windows
  startup command keep their existing paths.
- A recovery process watches the updater, and an independent Windows login
  recovery entry remains pending during a normal-profile installation. The
  transaction journal and helper beside the installation allow interrupted swaps
  to be rolled back, including when the normal executable is temporarily absent.
  Recovery details are in the adjacent `.<installation-name>.ptb-update` directory.
  Permanent save snapshots are under the profile's `update-backups` directory.
- The first installation of v1.3.0 from v1.2.1 requires the existing manual ZIP
  procedure because the earlier application only contains release discovery.
  Automatic updates require a writable self-contained bundle with the helper.

### Isolated owner testing before publishing

Build the development branch, then run `scripts/Probar-actualizacions.cmd`.
The launcher creates a separate installation and profile in
`dist/auto-update-qa/manual` and offers successful updates, incorrect digest/size,
installation failure, startup failure, and three interruptions during the swap
or startup confirmation. It can also invoke recovery explicitly. Close the prior
test instance from its tray menu before selecting another scenario.

The fixture starts with a fictional game, inventory, and collection. Its provider
metrics and usage archive are obtained through the normal application refresh.
The local ZIP mimics a tagged build of the same version, so a successful update
changes the development label to the local release-like label. It is never a
published Release. Only the dedicated isolated install/profile/cache layout
accepts local assets and injected faults. Directly launching that test EXE also
binds it to the designated test save and cache. Ordinary parallel profiles can
check Releases but must use the dedicated test installation for automatic updates,
since a parallel profile can share the real program directory.

In Settings → About, confirm Download and install. For invalid downloads, the
current installation stays open with an error. For failed or interrupted installs,
check that the previous version reopens, then inspect the copies in
`profile/update-backups` and the transaction's `transaction.json` and `error.txt`.
A successful update must reopen at the same path with its collection, inventory,
preferences and usage history intact. The launcher's recovery option can be
used even when the ordinary test executable is temporarily absent.
