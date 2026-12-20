"""Prepare a repeatable, isolated local update fixture from the branch EXE."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from poketokenbar_windows.instance import exclusive_state_instance
from poketokenbar_windows.state import CatchRecord, GameState, MonState, StateStore
from poketokenbar_windows.update_install import JOURNAL, DONE_PHASES, read_journal, transaction_dir
from poketokenbar_windows.update_package import EXE_NAME, UPDATER_NAME, validate_install
from poketokenbar_windows.usage_history import update_usage_archive


BRANCH = "codex/auto-update"
SCENARIOS = (
    "success", "bad-hash", "bad-size", "fail-before-swap", "fail-startup",
    "interrupt-after-old", "interrupt-after-new", "interrupt-before-confirm",
)


def branch_bundle() -> Path:
    shared = Path(subprocess.check_output(
        ["git", "-C", str(ROOT), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        text=True,
    ).strip()).parent
    slug = BRANCH.replace("/", "-")
    suffix = hashlib.sha256(BRANCH.encode()).hexdigest()[:8]
    return shared / "dist" / "branches" / f"{slug}-{suffix}" / "PokeTokenBar-Windows"


def test_root(profile: str) -> Path:
    dist = branch_bundle().parents[2].resolve()
    root = dist / "auto-update-qa" / profile
    if root.resolve() != root or not root.is_relative_to(dist):
        raise ValueError("Unexpected test profile path")
    root.mkdir(parents=True, exist_ok=True)
    return root


def _remove_tree(root: Path, path: Path) -> None:
    if path.resolve().parent != root.resolve() or path.is_symlink():
        raise ValueError(f"Refusing to remove unexpected path: {path}")
    if path.exists():
        shutil.rmtree(path)


def _seed_save(root: Path) -> None:
    profile = root / "profile"
    profile.mkdir(exist_ok=True)
    if not (profile / "state.json").exists():
        stamp = datetime.now(timezone.utc).isoformat()
        state = GameState(
            language="gl", mon=MonState(403, [403, 404, 405], 1, 25_000_000, "common", False, "Hardy"),
            catches=[
                CatchRecord(6, 4, [4, 5, 6], "common", False, "Hardy", stamp, stamp),
                CatchRecord(404, 403, [403, 404, 405], "common", False, "Hardy", stamp),
            ],
            inventory={"rare_candy": 3, "mint": 2, "shiny_charm": 1},
            used_since_install=250_000_000, spent_tokens=10_000_000, candy_feature_seeded=True,
        )
        StateStore(profile / "state.json").save(state)
    if not (profile / "settings.ini").exists():
        (profile / "settings.ini").write_text(
            "[General]\ntheme=light\nrefresh_minutes=5\n", encoding="utf-8"
        )
    if not (profile / "usage-history.sqlite3").exists():
        update_usage_archive(profile / "usage-history.sqlite3", {}, through=date.today())


def _asset(root: Path, source: Path, manifest: dict) -> dict:
    metadata = root / "fixture-build.json"
    archive = root / "fixture.zip"
    if metadata.is_file() and archive.is_file():
        cached = json.loads(metadata.read_text(encoding="utf-8"))
        if cached["commit"] == manifest["commit"] and cached["size"] == archive.stat().st_size:
            return cached
    print("Creating a local fixture ZIP from the branch build…", flush=True)
    temporary = archive.with_suffix(".tmp")
    target_manifest = dict(manifest, release=True, display_version=f"v{manifest['version']}",
                           fixture=True)
    with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as package:
        for path in source.rglob("*"):
            if not path.is_file():
                continue
            relative = path.relative_to(source).as_posix()
            if relative == "build-info.json":
                package.writestr(relative, json.dumps(target_manifest, indent=2))
            else:
                package.write(path, relative)
    digest = hashlib.sha256()
    with temporary.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    temporary.replace(archive)
    cached = {"commit": manifest["commit"], "tag": f"v{manifest['version']}",
              "sha256": digest.hexdigest(), "size": archive.stat().st_size}
    metadata.write_text(json.dumps(cached, indent=2), encoding="utf-8")
    return cached


def prepare(root: Path, scenario: str, *, require_current: bool = True) -> Path:
    source = branch_bundle()
    manifest = validate_install(source)
    if manifest.get("branch") != BRANCH or manifest.get("release") is not False:
        raise ValueError("Build codex/auto-update before preparing the local development fixture")
    if require_current:
        commit = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", BRANCH], text=True).strip()
        if manifest["commit"] != commit:
            raise ValueError("The branch EXE is stale. Run scripts/build-exe.ps1 first.")
    folder = root / "PokeTokenBar-Windows"
    stage = root / ".test-source"
    previous = root / ".test-previous"
    work = transaction_dir(folder)
    for path in (root / "profile", root / "cache", folder, work, stage, previous):
        if path.resolve() != path or path.is_symlink():
            raise ValueError(f"Test profile paths must not link elsewhere: {path}")
    (root / ".ptb-isolated-profile").write_text("PokeTokenBar isolated update test\n", encoding="utf-8")
    if (work / JOURNAL).exists() and read_journal(work)["phase"] not in DONE_PHASES:
        raise ValueError("Recover the interrupted fixture before choosing another scenario")
    if work.exists():
        # Ensure a recovery helper has finished before replacing the test copy.
        with exclusive_state_instance(work / "update"):
            pass
    with exclusive_state_instance(root / "profile" / "state.json"):
        _seed_save(root)
        if previous.exists() and not folder.exists():
            previous.rename(folder)
        _remove_tree(root, stage)
        _remove_tree(root, previous)
        print("Copying the branch EXE to the isolated installation…", flush=True)
        shutil.copytree(source, stage)
        _asset_data = _asset(root, source, manifest)
        if folder.exists():
            if folder.resolve().parent != root.resolve():
                raise ValueError("Unexpected test installation path")
            folder.rename(previous)
        try:
            stage.rename(folder)
        except OSError:
            if previous.exists():
                previous.rename(folder)
            raise
        _remove_tree(root, previous)
        config = dict(_asset_data, kind="local-update-test", fault=scenario)
        if scenario == "bad-hash":
            config["sha256"] = "0" * 64
        elif scenario == "bad-size":
            config["size"] += 1
        (root / "update-test-fixture.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
        (root / "fixture-notes.txt").write_text(
            f"LOCAL UPDATE FIXTURE - {scenario}\n"
            "The seeded game, inventory and collection are fictional. Provider metrics remain real.\n"
            "The target ZIP mimics a tagged build of the same version; no GitHub release is published.\n"
            "The normal game, settings, cache and Windows autostart are unaffected.\n"
            "Permanent update backups: profile/update-backups/\n", encoding="utf-8"
        )
    return folder


def environment(root: Path) -> dict:
    return dict(os.environ, PTB_STATE_DIR=str(root / "profile"), PTB_CACHE_DIR=str(root / "cache"))


def launch(root: Path, *, recover: bool = False) -> None:
    folder = root / "PokeTokenBar-Windows"
    work = transaction_dir(folder)
    command = [str(work / UPDATER_NAME), "--recover"] if recover else [str(folder / EXE_NAME)]
    subprocess.Popen(command, cwd=root, env=environment(root))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", choices=(*SCENARIOS, "recover"))
    parser.add_argument("--profile", default="manual", choices=("manual", "automated"))
    parser.add_argument("--prepare-only", action="store_true")
    args = parser.parse_args()
    root = test_root(args.profile)
    if args.scenario == "recover":
        launch(root, recover=True)
        return
    prepare(root, args.scenario)
    print(f"Test profile: {root}", flush=True)
    if not args.prepare_only:
        launch(root)


if __name__ == "__main__":
    main()
