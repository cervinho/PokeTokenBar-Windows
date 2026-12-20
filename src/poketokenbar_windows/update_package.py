"""Verify and stage a Windows release ZIP without executing its contents."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import stat
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable
from urllib.parse import urlsplit


EXE_NAME = "PokeTokenBar-Windows.exe"
UPDATER_NAME = "PokeTokenBar-Updater.exe"
ASSET_NAME = "PokeTokenBar-Windows.zip"
RELEASE_ROOT = "https://github.com/cervinho/PokeTokenBar-Windows/releases/download/"
PACKAGE_FILES = {EXE_NAME, UPDATER_NAME, "build-info.json", "Probar-en-paralelo.cmd"}
MAX_ARCHIVE_BYTES = 2 * 1024**3
MAX_EXPANDED_BYTES = 4 * 1024**3
_WINDOWS_RESERVED = re.compile(r"^(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])$", re.I)
_DOWNLOAD_HOSTS = {
    "github.com", "release-assets.githubusercontent.com",
    "objects.githubusercontent.com", "github-releases.githubusercontent.com",
}


@dataclass(frozen=True)
class ReleaseAsset:
    url: str
    sha256: str
    size: int


def release_asset(payload: dict, tag: str) -> ReleaseAsset | None:
    """Only accept the canonical Windows asset with GitHub's published digest."""
    assets = payload.get("assets")
    if not isinstance(assets, list):
        return None
    names = {ASSET_NAME, f"PokeTokenBar-Windows-{tag}.zip"}
    matches = [
        asset for asset in assets
        if isinstance(asset, dict) and isinstance(asset.get("name"), str) and asset["name"] in names
    ]
    if len(matches) != 1:
        return None
    asset = matches[0]
    expected_url = f"{RELEASE_ROOT}{tag}/{asset['name']}"
    digest = asset.get("digest")
    size = asset.get("size")
    if (asset.get("state") != "uploaded" or asset.get("browser_download_url") != expected_url
            or not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
            or type(size) is not int or not 0 < size <= MAX_ARCHIVE_BYTES):
        return None
    return ReleaseAsset(expected_url, digest[7:], size)


def _trusted_download_url(url: str) -> bool:
    parsed = urlsplit(url)
    return (
        parsed.scheme == "https" and parsed.netloc.lower() in _DOWNLOAD_HOSTS
        and not parsed.fragment
    )


class _ReleaseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _trusted_download_url(newurl):
            raise ValueError("Release download redirected outside GitHub HTTPS")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def verify_archive(path: Path, asset: ReleaseAsset) -> None:
    if path.stat().st_size != asset.size:
        raise ValueError("Release download size does not match GitHub")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != asset.sha256:
        raise ValueError("Release download SHA-256 does not match GitHub")


def download_archive(asset: ReleaseAsset, destination: Path, progress: Callable[[int], None]) -> None:
    if not asset.url.startswith(RELEASE_ROOT) or not _trusted_download_url(asset.url):
        raise ValueError("Invalid release download URL")
    request = urllib.request.Request(asset.url, headers={"User-Agent": "PokeTokenBar-Windows"})
    opener = urllib.request.build_opener(_ReleaseRedirect())
    with opener.open(request, timeout=30) as response, destination.open("xb") as target:
        if not _trusted_download_url(response.geturl()):
            raise ValueError("Untrusted release download origin")
        received = 0
        for chunk in iter(lambda: response.read(1024 * 1024), b""):
            received += len(chunk)
            if received > asset.size:
                raise ValueError("Release download exceeds its published size")
            target.write(chunk)
            progress(min(99, received * 100 // asset.size))
    verify_archive(destination, asset)
    progress(100)


def _member_path(member: zipfile.ZipInfo) -> PurePosixPath:
    name = member.filename.rstrip("/")
    parts = name.split("/")
    if (member.orig_filename != member.filename or not name or any(
        not part or part in {".", ".."} or part.endswith((".", " "))
        or any(ord(char) < 32 or char in '\\:<>|?*"' for char in part)
        or _WINDOWS_RESERVED.fullmatch(part.split(".")[0].rstrip(" "))
        for part in parts
    )):
        raise ValueError(f"Unsafe ZIP member: {member.filename}")
    mode = stat.S_IFMT(member.external_attr >> 16)
    if mode not in (0, stat.S_IFREG, stat.S_IFDIR) or member.flag_bits & 1:
        raise ValueError(f"Unsupported ZIP member: {member.filename}")
    if member.external_attr & 0x400:
        raise ValueError(f"ZIP member is a reparse point: {member.filename}")
    return PurePosixPath(*parts)


def validate_install(folder: Path, version: str | None = None, *, release: bool = False) -> dict:
    """Only replace a self-contained, recognized PyInstaller directory."""
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError("Installation directory is invalid")
    entries = {item.name for item in folder.iterdir()}
    if not {EXE_NAME, UPDATER_NAME, "build-info.json", "_internal"} <= entries:
        raise ValueError("This installation does not contain the independent updater")
    if entries - PACKAGE_FILES - {"_internal"}:
        raise ValueError("Installation contains additional files; use a manual update")
    if not (folder / "_internal").is_dir():
        raise ValueError("Application runtime is missing")
    for path in folder.iterdir():
        if path.is_symlink() or getattr(path.stat(follow_symlinks=False), "st_file_attributes", 0) & 0x400:
            raise ValueError("Installation contains a link or reparse point")
        if path.name != "_internal" and not path.is_file():
            raise ValueError("Unexpected installation entry")
    manifest = json.loads((folder / "build-info.json").read_text(encoding="utf-8-sig"))
    if (not isinstance(manifest, dict) or not isinstance(manifest.get("version"), str)
            or not re.fullmatch(r"\d+\.\d+\.\d+", manifest["version"])
            or (version is not None and manifest["version"] != version.removeprefix("v"))):
        raise ValueError("Release build identity does not match the selected version")
    if release and (manifest.get("release") is not True
                    or not re.fullmatch(r"[a-f0-9]{40}", str(manifest.get("commit", "")))):
        raise ValueError("ZIP does not contain a tagged Windows release")
    return manifest


def extract_release(archive: Path, staging: Path, tag: str) -> None:
    """Extract only the expected layout; reject Windows aliases and ZIP traversal."""
    with zipfile.ZipFile(archive) as package:
        members = package.infolist()
        expanded = sum(member.file_size for member in members)
        if expanded > MAX_EXPANDED_BYTES or shutil.disk_usage(staging.parent).free < expanded:
            raise ValueError("Release is too large or there is insufficient disk space")
        paths = {}
        seen = set()
        for member in members:
            path = _member_path(member)
            if path.parts[0] not in PACKAGE_FILES | {"_internal"}:
                raise ValueError(f"Unexpected release content: {path}")
            if path.parts[0] in PACKAGE_FILES and (len(path.parts) != 1 or member.is_dir()):
                raise ValueError(f"Invalid release file: {path}")
            key = str(path).casefold()
            if key in seen:
                raise ValueError(f"Duplicate ZIP member: {path}")
            seen.add(key)
            # Windows treats all components case-insensitively.
            for parent in (path, *path.parents):
                prior = paths.setdefault(str(parent).casefold(), str(parent))
                if prior != str(parent):
                    raise ValueError(f"Conflicting ZIP paths: {path}")
        staging.mkdir()
        for member in members:
            target = staging.joinpath(*_member_path(member).parts)
            if member.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with package.open(member) as source, target.open("xb") as output:
                shutil.copyfileobj(source, output, 1024 * 1024)
    validate_install(staging, tag, release=True)
