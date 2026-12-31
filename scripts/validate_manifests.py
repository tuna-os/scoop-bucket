#!/usr/bin/env python3
"""Validate the repository's Scoop manifests without external dependencies."""

import json
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit


REQUIRED_FIELDS = ("version", "description", "homepage", "license")
INSTALL_FIELDS = ("bin", "shortcuts", "installer")
SUPPORTED_ARCHITECTURES = frozenset({"32bit", "64bit", "arm64"})
# Scoop verifies a download with the algorithm named by the hash prefix, and
# with SHA-256 when the digest carries no prefix. Only the two collision-
# resistant algorithms are accepted here: a manifest pinned with md5: or sha1:
# would install under an algorithm an attacker can forge a collision for.
HASH_DIGEST_LENGTHS = {"sha256": 64, "sha512": 128}
# Placeholders Scoop fills in before it downloads from an autoupdate or checkver
# URL. The version ones are defined everywhere; the others are defined only for
# "autoupdate ... hash.url", where Scoop derives them from the download URL
# that is already validated. Longer names come first so that "$urlNoExt" is not
# read as "$url" followed by "NoExt".
VERSION_PLACEHOLDERS = (
    "$preReleaseVersion",
    "$underscoreVersion",
    "$majorVersion",
    "$minorVersion",
    "$patchVersion",
    "$cleanVersion",
    "$buildVersion",
    "$dashVersion",
    "$dotVersion",
    "$version",
)
HASH_URL_PLACEHOLDERS = {
    "$basenameNoExt": "file",
    "$basename": "file.zip",
    "$urlNoExt": "https://example.com/file",
    "$url": "https://example.com/file.zip",
    "$baseurl": "https://example.com",
}
MATCH_PLACEHOLDER = re.compile(r"\$match\w*")
HEX_DIGITS = set("0123456789abcdefABCDEF")
VERSION_CHARACTERS = set(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-+_"
)


def _key_errors(fields: dict, location: str) -> list[str]:
    # Scoop is PowerShell, which matches a key without regard to case: it reads
    # "Architecture" or "URL" as the lower-case field. This validator matches
    # exact names, so a key in another case would be installed from and never
    # checked. Non-ASCII letters are refused for the same reason: some of them
    # upper-case to an ASCII letter.
    return [
        f"{location}: key '{key}' must be lower-case ASCII"
        for key in fields
        if not key.isascii() or key != key.lower()
    ]


def _version_error(version: object, location: str) -> str | None:
    # Scoop turns the hash check off when the version is "nightly" (compared
    # without regard to case): the pinned digest stays in the manifest and is
    # never used. Scoop itself accepts only word characters and ".-+_" in a
    # version; the ASCII subset is required here so that no other spelling can
    # compare equal to "nightly" in PowerShell and not in this check.
    if not isinstance(version, str) or not version:
        return None  # reported as a missing required field
    if not version.isascii() or not set(version) <= VERSION_CHARACTERS:
        return f"{location}: version may contain only ASCII letters, digits and . - + _"
    if version.lower() == "nightly":
        return f"{location}: version 'nightly' makes Scoop skip the hash check"
    return None


def _is_valid_url(url: object) -> bool:
    if not isinstance(url, str) or not url.startswith("https://"):
        return False
    # Checked on the raw string: urlsplit silently drops tabs and newlines.
    # Only printable ASCII is accepted, and no backslash: Scoop (.NET Uri)
    # reads "\\" as a path separator, so it can pick another host than urlsplit.
    if any(not 0x21 <= ord(character) < 0x7F or character == "\\" for character in url):
        return False
    try:
        parts = urlsplit(url)
        parts.port  # raises ValueError for a non-numeric or out-of-range port
        return bool(parts.hostname)
    except ValueError:  # malformed IPv6 host or bad port
        return False


def _hash_error(digest: object, location: str) -> str | None:
    if not isinstance(digest, str) or not digest:
        return f"{location}: hash must be a non-empty string"
    algorithm, separator, body = digest.rpartition(":")
    algorithm = algorithm.lower() if separator else "sha256"
    length = HASH_DIGEST_LENGTHS.get(algorithm)
    if length is None:
        accepted = ", ".join(sorted(HASH_DIGEST_LENGTHS))
        return f"{location}: hash algorithm '{algorithm}' is not accepted; use {accepted}"
    if len(body) != length or not set(body) <= HEX_DIGITS:
        return f"{location}: hash must be {length} hex characters for {algorithm}"
    return None


def validate_download(download: dict, location: str) -> list[str]:
    errors: list[str] = []
    url = download.get("url")
    digest = download.get("hash")
    if url is None:
        return [f"{location}: missing url"]
    if digest is None:
        return [f"{location}: missing hash"]
    if isinstance(url, list):
        if not url or not all(_is_valid_url(item) for item in url):
            errors.append(f"{location}: url must contain valid https URLs")
        if not isinstance(digest, list) or len(url) != len(digest):
            errors.append(f"{location}: url and hash lists must have equal length")
        else:
            errors.extend(
                error
                for index, item in enumerate(digest)
                if (error := _hash_error(item, f"{location} hash[{index}]"))
            )
        return errors
    if not _is_valid_url(url):
        errors.append(f"{location}: url must be a valid https URL or list")
    # Checked even when the URL is already rejected: both halves of the
    # integrity contract should be reported in one run, not one per fix.
    error = _hash_error(digest, location)
    if error:
        errors.append(error)
    return errors


def _autoupdate_url_error(url: object, location: str, *, hash_url: bool = False) -> str | None:
    # Dummy values keep a template such as "$baseurl/checksums.txt" from failing
    # the https check. A dummy never supplies the scheme of a URL that lacks
    # one, so a placeholder cannot hide an http:// URL.
    if isinstance(url, str):
        if hash_url:
            for placeholder, dummy in HASH_URL_PLACEHOLDERS.items():
                url = url.replace(placeholder, dummy)
        for placeholder in VERSION_PLACEHOLDERS:
            url = url.replace(placeholder, "1.0.0")
        url = MATCH_PLACEHOLDER.sub("1", url)
    if _is_valid_url(url):
        return None
    return f"{location}: url must be a valid https URL"


def _autoupdate_urls(value: object, location: str) -> list[str]:
    if isinstance(value, list):
        if not value:
            return [f"{location}: url must not be an empty list"]
        return [
            error
            for index, item in enumerate(value)
            if (error := _autoupdate_url_error(item, f"{location}[{index}]"))
        ]
    error = _autoupdate_url_error(value, location)
    return [error] if error else []


def _autoupdate_hash_errors(digest: object, location: str) -> list[str]:
    # The hash is extracted from a file at autoupdate time, so it is not
    # required here; only a URL that the extraction downloads is checked.
    if isinstance(digest, str):
        return []
    if isinstance(digest, list):
        return [
            error
            for index, item in enumerate(digest)
            for error in _autoupdate_hash_errors(item, f"{location}[{index}]")
        ]
    if not isinstance(digest, dict):
        return [f"{location}: must be a string, list or object"]
    errors = _key_errors(digest, location)
    if "url" in digest:
        error = _autoupdate_url_error(digest["url"], f"{location}.url", hash_url=True)
        if error:
            errors.append(error)
    return errors


def _autoupdate_download_errors(download: object, location: str) -> list[str]:
    if not isinstance(download, dict):
        return [f"{location}: must be an object"]
    # Key case is checked by the caller, which owns the object's keys.
    errors: list[str] = []
    if "url" in download:
        errors.extend(_autoupdate_urls(download["url"], f"{location}.url"))
    if "hash" in download:
        errors.extend(_autoupdate_hash_errors(download["hash"], f"{location}.hash"))
    return errors


def _unsupported_architecture(location: str) -> str:
    accepted = ", ".join(sorted(SUPPORTED_ARCHITECTURES))
    return f"{location}: unsupported architecture; use {accepted}"


def validate_autoupdate(autoupdate: object, location: str) -> list[str]:
    if not isinstance(autoupdate, dict):
        return [f"{location}: autoupdate must be an object"]
    location = f"{location} autoupdate"
    errors = _key_errors(autoupdate, location)
    errors.extend(
        _autoupdate_download_errors(
            {key: value for key, value in autoupdate.items() if key != "architecture"},
            location,
        )
    )
    architecture = autoupdate.get("architecture")
    if "architecture" in autoupdate:
        if not isinstance(architecture, dict) or not architecture:
            errors.append(f"{location}.architecture: must be a non-empty object")
        else:
            for name, download in architecture.items():
                if name not in SUPPORTED_ARCHITECTURES:
                    errors.append(_unsupported_architecture(f"{location}.architecture.{name}"))
                entry = f"{location}.architecture.{name}"
                if isinstance(download, dict):
                    errors.extend(_key_errors(download, entry))
                errors.extend(_autoupdate_download_errors(download, entry))
    return errors


def validate_checkver(checkver: object, location: str) -> list[str]:
    # Scoop fetches checkver.url, and checkver.github, to learn the next
    # version. A string checkver is a regular expression run against the
    # homepage, not a URL.
    location = f"{location} checkver"
    if isinstance(checkver, str):
        return []
    if not isinstance(checkver, dict):
        return [f"{location}: checkver must be a string or an object"]
    errors = _key_errors(checkver, location)
    for field in ("url", "github"):
        if field in checkver:
            error = _autoupdate_url_error(checkver[field], f"{location}.{field}")
            if error:
                errors.append(error)
    return errors


def _is_string_list(value: object) -> bool:
    return (
        isinstance(value, list)
        and bool(value)
        and all(isinstance(item, str) and item for item in value)
    )


def _install_field_error(field: str, value: object) -> str | None:
    """Return why an install field cannot install anything, or None if it can."""
    if field == "bin":
        # Scoop accepts a file name, or a list of file names and
        # [file, alias, arguments...] lists.
        if isinstance(value, str) and value:
            return None
        if (
            isinstance(value, list)
            and value
            and all(
                (isinstance(item, str) and item) or _is_string_list(item)
                for item in value
            )
        ):
            return None
        return "bin must be a non-empty string or a non-empty list of strings or string lists"
    if field == "shortcuts":
        # Scoop reads each shortcut as [target, name, arguments, icon], and
        # needs at least the target and the name.
        if (
            isinstance(value, list)
            and value
            and all(_is_string_list(item) and 2 <= len(item) <= 4 for item in value)
        ):
            return None
        return "shortcuts must be a non-empty list of lists of 2 to 4 non-empty strings"
    # Without a file, args or script, Scoop has nothing to run.
    if isinstance(value, dict):
        file = value.get("file")
        if (isinstance(file, str) and file) or any(
            (isinstance(item, str) and item) or _is_string_list(item)
            for item in (value.get("args"), value.get("script"))
        ):
            return None
    return (
        "installer must be an object with a non-empty string file, "
        "or args or script as a non-empty string or list of non-empty strings"
    )


def _install_errors(fields: dict, location: str) -> list[str]:
    return [
        f"{location}: {error}"
        for field in INSTALL_FIELDS
        if field in fields
        if (error := _install_field_error(field, fields[field]))
    ]


def _has_install_entry(fields: dict) -> bool:
    return any(
        field in fields and _install_field_error(field, fields[field]) is None
        for field in INSTALL_FIELDS
    )


def _is_blank(value: object) -> bool:
    return not isinstance(value, str) or not value.strip()


def _license_errors(license_value: object, location: str) -> list[str]:
    # Scoop accepts a license as an identifier string, or as an object with an
    # identifier and an optional URL for licenses that have no SPDX identifier.
    if license_value is None or (isinstance(license_value, str) and _is_blank(license_value)):
        return [f"{location}: missing non-empty license"]
    if isinstance(license_value, str):
        return []
    if not isinstance(license_value, dict):
        kind = type(license_value).__name__
        return [
            f"{location}: license must be a string or an object with an identifier, not {kind}"
        ]
    errors = _key_errors(license_value, f"{location} license")
    if _is_blank(license_value.get("identifier")):
        errors.append(f"{location}: license.identifier must be a non-blank string")
    if "url" in license_value and not _is_valid_url(license_value["url"]):
        errors.append(f"{location}: license.url must be a valid https URL")
    return errors


def validate_manifest(path: Path) -> list[str]:
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as error:
        return [f"{path}: invalid JSON: {error}"]

    if not isinstance(manifest, dict):
        return [f"{path}: manifest must be a JSON object"]

    errors = [
        f"{path}: missing non-empty {field}"
        for field in REQUIRED_FIELDS
        if field != "license"
        and (
            not isinstance(manifest.get(field), str)
            or not manifest[field]
            # A blank version is reported by _version_error below.
            or (field != "version" and _is_blank(manifest[field]))
        )
    ]
    # Scoop's checkver fetches the homepage when checkver names no other source.
    homepage = manifest.get("homepage")
    if not _is_blank(homepage) and not _is_valid_url(homepage):
        errors.append(f"{path}: homepage must be a valid https URL")
    errors.extend(_license_errors(manifest.get("license"), str(path)))
    errors.extend(_install_errors(manifest, str(path)))
    # Scoop reads an install field from the architecture entry first and from
    # the top level second, so a usable one in every entry is enough.
    architecture = manifest.get("architecture")
    if not _has_install_entry(manifest) and not (
        isinstance(architecture, dict)
        and architecture
        and all(
            isinstance(entry, dict) and _has_install_entry(entry)
            for entry in architecture.values()
        )
    ):
        errors.append(f"{path}: expected one of {', '.join(INSTALL_FIELDS)}")

    errors.extend(_key_errors(manifest, str(path)))
    if error := _version_error(manifest.get("version"), str(path)):
        errors.append(error)

    if "autoupdate" in manifest:
        errors.extend(validate_autoupdate(manifest["autoupdate"], str(path)))
    if "checkver" in manifest:
        errors.extend(validate_checkver(manifest["checkver"], str(path)))

    # Scoop reads url and hash from the architecture entry first and from the
    # top level second. A top-level download next to `architecture` is the one
    # an unlisted architecture installs, so it is checked whenever it is there.
    if architecture is None or "url" in manifest or "hash" in manifest:
        errors.extend(validate_download(manifest, str(path)))
    if architecture is None:
        return errors
    if not isinstance(architecture, dict) or not architecture:
        errors.append(f"{path}: architecture must be a non-empty object")
    else:
        for name, download in architecture.items():
            if name not in SUPPORTED_ARCHITECTURES:
                errors.append(_unsupported_architecture(f"{path} architecture.{name}"))
            if not isinstance(download, dict):
                errors.append(f"{path} architecture.{name}: must be an object")
            else:
                errors.extend(_key_errors(download, f"{path} architecture.{name}"))
                errors.extend(
                    validate_download(download, f"{path} architecture.{name}")
                )
                errors.extend(_install_errors(download, f"{path} architecture.{name}"))
    return errors


def main(bucket: Path = Path("bucket"), allow_empty: bool = True) -> int:
    # Resolve bucket path against repository root, not the current working directory.
    # This prevents the validator from being pointed at nothing by accident.
    repo_root = Path(__file__).parent.parent
    bucket = bucket if bucket.is_absolute() else repo_root / bucket
    
    if not bucket.is_dir():
        print(f"Error: bucket directory not found: {bucket}", file=sys.stderr)
        return 1
    
    # Scoop finds a manifest in any subdirectory of the bucket, and Windows
    # matches the .json suffix without regard to case.
    manifests = sorted(
        path
        for path in bucket.rglob("*")
        if path.is_file() and path.suffix.lower() == ".json"
    )
    if not manifests:
        if allow_empty:
            print("No manifests published yet; nothing to validate.")
            return 0
        else:
            print(f"Error: no manifests found in {bucket}", file=sys.stderr)
            return 1

    errors = [error for path in manifests for error in validate_manifest(path)]
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print(f"Validated {len(manifests)} manifest(s).")
    return 0


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Validate Scoop manifests")
    parser.add_argument(
        "--bucket",
        type=Path,
        default=Path("bucket"),
        help="Path to manifests directory (default: bucket/)",
    )
    parser.add_argument(
        "--forbid-empty",
        action="store_true",
        help="Fail if bucket is empty (default: allow empty during bootstrap)",
    )
    args = parser.parse_args()
    raise SystemExit(main(args.bucket, allow_empty=not args.forbid_empty))
