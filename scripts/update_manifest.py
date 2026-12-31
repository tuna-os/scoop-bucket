#!/usr/bin/env python3
"""Generate bucket/bluefin-cli.json from the latest bluefin-cli release.

The bucket owns its own publication (#4): this script reads the producer's
latest stable GitHub release through the public API, takes the Windows archive
hashes from the release's checksums.txt, and writes the manifest. With
--check-freshness it writes nothing and fails when the committed manifest lags
a release that is older than the allowed window, so a skipped publication
cannot stay silently green. It also fails when the committed manifest is at the
newest release but is not the file this script writes for it, so a manifest
changed after publication cannot stay silently green either.

Standard library only, like the validator.
"""

import argparse
import http.client
import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:  # imported as scripts.update_manifest by the unit tests
    from scripts.validate_manifests import validate_manifest
except ImportError:  # run as python3 scripts/update_manifest.py
    from validate_manifests import validate_manifest


REPO_ROOT = Path(__file__).resolve().parent.parent
PACKAGE = "bluefin-cli"
PRODUCER = "tuna-os/bluefin-cli"
HOMEPAGE = f"https://github.com/{PRODUCER}"
# Kept equal to the scoops block in the producer's .goreleaser.yaml.
DESCRIPTION = (
    "Make your terminal experience awesome — shell config, tool bundles, "
    "and theming for any OS"
)
LICENSE = "Apache-2.0"
BINARY = "bluefin-cli.exe"
CHECKSUMS_ASSET = "checksums.txt"
# Scoop architecture name -> GoReleaser archive arch.
ARCHITECTURES = {"64bit": "amd64", "arm64": "arm64"}
DEFAULT_MAX_LAG = timedelta(hours=24)


class PublicationError(Exception):
    """The release does not carry what the manifest needs."""


def archive_name(version: str, arch: str) -> str:
    return f"{PACKAGE}_{version}_windows_{arch}.zip"


def parse_checksums(text: str) -> dict[str, str]:
    """Map file name to SHA-256 digest from a GoReleaser checksums.txt."""
    checksums = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2:
            digest, name = parts
            checksums[name.lstrip("*")] = digest.lower()
    return checksums


def release_version(release: dict) -> str:
    tag = release.get("tag_name")
    if not isinstance(tag, str) or not tag:
        raise PublicationError("release has no tag_name")
    return tag.removeprefix("v")


def require_release(release: object) -> dict:
    if not isinstance(release, dict):
        raise PublicationError("GitHub API returned a release that is not a JSON object")
    return release


def published_time(release: dict) -> datetime:
    value = release.get("published_at")
    if isinstance(value, str):
        published = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if published.tzinfo:
            return published
    raise PublicationError(
        f"release {release.get('tag_name')} has no usable published_at: {value!r}"
    )


def asset_url(release: dict, name: str) -> str:
    assets = release.get("assets", [])
    if not isinstance(assets, list):
        raise PublicationError(f"release {release.get('tag_name')} assets is not a list")
    for asset in assets:
        if not isinstance(asset, dict):
            raise PublicationError(
                f"release {release.get('tag_name')} has an asset that is not a JSON object"
            )
        if asset.get("name") == name:
            url = asset.get("browser_download_url")
            if not isinstance(url, str) or not url:
                raise PublicationError(f"asset {name} has no browser_download_url")
            return url
    raise PublicationError(f"release {release.get('tag_name')} has no asset {name}")


def build_manifest(release: dict, checksums: dict[str, str]) -> dict:
    version = release_version(release)
    tag = release["tag_name"]
    architecture = {}
    autoupdate_architecture = {}
    for scoop_arch, arch in ARCHITECTURES.items():
        name = archive_name(version, arch)
        if name not in checksums:
            raise PublicationError(f"{CHECKSUMS_ASSET} has no digest for {name}")
        architecture[scoop_arch] = {
            "url": asset_url(release, name),
            "hash": checksums[name],
        }
        autoupdate_architecture[scoop_arch] = {
            "url": (
                f"{HOMEPAGE}/releases/download/"
                f"{tag.replace(version, '$version')}/{archive_name('$version', arch)}"
            )
        }
    return {
        "version": version,
        "description": DESCRIPTION,
        "homepage": HOMEPAGE,
        "license": LICENSE,
        "architecture": architecture,
        "bin": BINARY,
        "checkver": {"github": HOMEPAGE},
        "autoupdate": {
            "architecture": autoupdate_architecture,
            "hash": {"url": f"$baseurl/{CHECKSUMS_ASSET}"},
        },
    }


def malformed_manifest_error(manifest_path: Path) -> str | None:
    """Return why the committed manifest cannot be read, or None when fine."""
    if not manifest_path.is_file():
        return None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return f"{manifest_path.name} is not readable JSON: {exc}"
    if not isinstance(data, dict):
        return f"{manifest_path.name} is not a JSON object"
    return None


def committed_version(manifest_path: Path) -> str | None:
    """The committed manifest's version, or None if missing or malformed."""
    if malformed_manifest_error(manifest_path) or not manifest_path.is_file():
        return None
    version = json.loads(manifest_path.read_text(encoding="utf-8")).get("version")
    return version if isinstance(version, str) else None


def unpublished_releases(manifest_path: Path, releases: list[dict]) -> list[dict]:
    """Return the releases newer than the committed manifest, newest first.

    `releases` is newest first. Walk until the committed version is found; a
    missing manifest (or a version beyond the list) leaves every release.
    """
    current = committed_version(manifest_path)
    missing = []
    for release in releases:
        if release_version(release) == current:
            break
        missing.append(release)
    return missing


def freshness_error(
    manifest_path: Path, releases: list[dict], now: datetime, max_lag: timedelta
) -> str | None:
    """Return why the manifest is stale, or None when it is fresh enough.

    Lag is measured from the oldest release the manifest is missing, so a
    producer that releases more often than the window cannot hide drift.
    """
    malformed = malformed_manifest_error(manifest_path)
    if malformed:
        return malformed
    missing = unpublished_releases(manifest_path, releases)
    if not missing:
        return None
    oldest = missing[-1]
    lag = now - published_time(oldest)
    if lag <= max_lag:
        return None
    hours = int(lag.total_seconds() // 3600)
    current = committed_version(manifest_path)
    return (
        f"{manifest_path.name} is at {current or 'nothing'}, but {PRODUCER} "
        f"released {release_version(oldest)} {hours}h ago (limit "
        f"{int(max_lag.total_seconds() // 3600)}h); {len(missing)} release(s) unpublished"
    )


def render(manifest: dict) -> str:
    """The exact text written to bucket/ for a manifest."""
    return json.dumps(manifest, indent=4, ensure_ascii=False) + "\n"


def drift_error(manifest_path: Path, expected: dict) -> str | None:
    """Return why the committed manifest is not the generated one, or None.

    The version comparison in freshness_error cannot see a download URL or
    hash that was changed without a version change. The validator accepts any
    https URL with a well-formed digest, so this comparison is the only check
    that the committed manifest still installs the producer's release.
    """
    text = manifest_path.read_text(encoding="utf-8")
    if text == render(expected):
        return None
    try:
        committed = json.loads(text)
    except json.JSONDecodeError:
        committed = None
    if not isinstance(committed, dict):
        committed = {}
    fields = sorted(
        key for key in committed.keys() | expected.keys()
        if committed.get(key) != expected.get(key)
    )
    return (
        f"{manifest_path.name} is at {expected['version']} but is not the manifest "
        f"generated from {PRODUCER} {expected['version']} "
        f"(differs in: {', '.join(fields) or 'the text only; the parsed fields are equal'})"
    )


def _fetch(url: str, accept: str) -> bytes:
    request = urllib.request.Request(url, headers={"Accept": accept})
    token = os.environ.get("GITHUB_TOKEN")
    if token and url.startswith("https://api.github.com/"):
        request.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


def fetch_latest_release() -> dict:
    url = f"https://api.github.com/repos/{PRODUCER}/releases/latest"
    return require_release(json.loads(_fetch(url, "application/vnd.github+json")))


def fetch_stable_releases() -> list[dict]:
    """Stable releases, newest first (one page of the releases list)."""
    url = f"https://api.github.com/repos/{PRODUCER}/releases?per_page=100"
    releases = json.loads(_fetch(url, "application/vnd.github+json"))
    if not isinstance(releases, list):
        raise PublicationError("GitHub API returned releases that are not a list")
    releases = [require_release(r) for r in releases]
    return [r for r in releases if not r.get("draft") and not r.get("prerelease")]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--output",
        type=Path,
        default=REPO_ROOT / "bucket" / f"{PACKAGE}.json",
        help="manifest path (default: bucket/bluefin-cli.json)",
    )
    parser.add_argument(
        "--check-freshness",
        action="store_true",
        help=(
            "write nothing; fail if the manifest lags the latest release too long, "
            "or is at the latest release and is not the generated file"
        ),
    )
    parser.add_argument(
        "--max-lag-hours",
        type=float,
        default=DEFAULT_MAX_LAG.total_seconds() / 3600,
        help="allowed lag for --check-freshness (default: 24)",
    )
    args = parser.parse_args(argv)

    try:
        try:
            max_lag = timedelta(hours=args.max_lag_hours)
        except (OverflowError, ValueError) as error:
            raise PublicationError(
                f"--max-lag-hours {args.max_lag_hours} is out of range"
            ) from error
        if args.check_freshness:
            releases = fetch_stable_releases()
            if not releases:
                raise PublicationError(f"no stable releases published by {PRODUCER}")
            error = freshness_error(
                args.output,
                releases,
                datetime.now(timezone.utc),
                max_lag,
            )
            if error:
                print(f"Error: {error}", file=sys.stderr)
                return 1
            missing = unpublished_releases(args.output, releases)
            if not missing:
                current = releases[0]
                checksums_text = _fetch(
                    asset_url(current, CHECKSUMS_ASSET), "application/octet-stream"
                )
                expected = build_manifest(current, parse_checksums(checksums_text.decode("utf-8")))
                error = drift_error(args.output, expected)
                if error:
                    print(f"Error: {error}", file=sys.stderr)
                    return 1
            if missing:
                print(
                    f"{args.output.name} is behind {PRODUCER} by {len(missing)} "
                    f"release(s), inside the {args.max_lag_hours:g}h window."
                )
            else:
                print(f"{args.output.name} is current with {PRODUCER} {releases[0]['tag_name']}.")
            return 0
        release = fetch_latest_release()
        checksums_text = _fetch(asset_url(release, CHECKSUMS_ASSET), "application/octet-stream")
        manifest = build_manifest(release, parse_checksums(checksums_text.decode("utf-8")))
    except PublicationError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, http.client.HTTPException) as error:
        print(f"Error: could not fetch or parse the release data: {error!r}", file=sys.stderr)
        return 1

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(render(manifest), encoding="utf-8")
    errors = validate_manifest(args.output)
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print(f"Wrote {args.output} for {PACKAGE} {manifest['version']}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
