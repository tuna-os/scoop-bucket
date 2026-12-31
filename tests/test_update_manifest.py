import contextlib
import http.client
import io
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from scripts import update_manifest
from scripts.update_manifest import (
    PublicationError,
    build_manifest,
    drift_error,
    freshness_error,
    parse_checksums,
    render,
    unpublished_releases,
)
from scripts.validate_manifests import validate_manifest


BASE = "https://github.com/tuna-os/bluefin-cli/releases/download/v1.2.3"
AMD64 = "bluefin-cli_1.2.3_windows_amd64.zip"
ARM64 = "bluefin-cli_1.2.3_windows_arm64.zip"
CHECKSUMS = (
    f"{'a' * 64}  {AMD64}\n"
    f"{'b' * 64}  {ARM64}\n"
    f"{'c' * 64}  bluefin-cli-plus_1.2.3_windows_amd64.zip\n"
    f"{'d' * 64}  bluefin-cli_1.2.3_linux_amd64.tar.gz\n"
)
PUBLISHED = datetime(2026, 11, 18, 12, 0, tzinfo=timezone.utc)


def release(**overrides):
    names = [AMD64, ARM64, "checksums.txt", "bluefin-cli-plus_1.2.3_windows_amd64.zip"]
    return {
        "tag_name": "v1.2.3",
        "published_at": PUBLISHED.isoformat().replace("+00:00", "Z"),
        "assets": [{"name": name, "browser_download_url": f"{BASE}/{name}"} for name in names],
    } | overrides


class BuildManifestTests(unittest.TestCase):
    def test_standard_windows_archives_with_release_digests(self):
        manifest = build_manifest(release(), parse_checksums(CHECKSUMS))
        self.assertEqual(manifest["version"], "1.2.3")
        self.assertEqual(
            manifest["architecture"],
            {
                "64bit": {"url": f"{BASE}/{AMD64}", "hash": "a" * 64},
                "arm64": {"url": f"{BASE}/{ARM64}", "hash": "b" * 64},
            },
        )
        self.assertEqual(manifest["bin"], "bluefin-cli.exe")

    def test_autoupdate_templates_follow_the_release_layout(self):
        autoupdate = build_manifest(release(), parse_checksums(CHECKSUMS))["autoupdate"]
        self.assertEqual(
            autoupdate["architecture"]["64bit"]["url"],
            "https://github.com/tuna-os/bluefin-cli/releases/download/"
            "v$version/bluefin-cli_$version_windows_amd64.zip",
        )
        self.assertEqual(autoupdate["hash"], {"url": "$baseurl/checksums.txt"})

    def test_generated_manifest_passes_the_validator(self):
        manifest = build_manifest(release(), parse_checksums(CHECKSUMS))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bluefin-cli.json"
            path.write_text(json.dumps(manifest), encoding="utf-8")
            self.assertEqual(validate_manifest(path), [])

    def test_missing_digest_is_an_error_not_an_unpinned_download(self):
        checksums = parse_checksums(CHECKSUMS)
        del checksums[ARM64]
        with self.assertRaisesRegex(PublicationError, ARM64):
            build_manifest(release(), checksums)

    def test_missing_asset_is_an_error(self):
        assets = [asset for asset in release()["assets"] if asset["name"] != AMD64]
        with self.assertRaisesRegex(PublicationError, AMD64):
            build_manifest(release(assets=assets), parse_checksums(CHECKSUMS))

    def test_unusable_tag_or_download_url_is_an_error(self):
        for value in (None, "", 7):
            with self.subTest(value=value):
                with self.assertRaisesRegex(PublicationError, "no tag_name"):
                    update_manifest.release_version({"tag_name": value})
                asset = {"name": AMD64, "browser_download_url": value}
                with self.assertRaisesRegex(PublicationError, "no browser_download_url"):
                    update_manifest.asset_url({"assets": [asset]}, AMD64)

    def test_checksums_accept_binary_mode_marker(self):
        self.assertEqual(parse_checksums(f"{'A' * 64} *{AMD64}\n"), {AMD64: "a" * 64})


class FreshnessTests(unittest.TestCase):
    def check(self, current_version, age, releases=None, max_lag=timedelta(hours=24)):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bluefin-cli.json"
            if current_version is not None:
                path.write_text(json.dumps({"version": current_version}), encoding="utf-8")
            return freshness_error(
                path, releases or [release()], PUBLISHED + age, max_lag
            )

    def test_matching_version_is_fresh_however_old(self):
        self.assertIsNone(self.check("1.2.3", timedelta(days=30)))

    def test_lag_inside_window_is_tolerated(self):
        self.assertIsNone(self.check("1.2.2", timedelta(hours=23)))

    def test_lag_past_window_fails(self):
        error = self.check("1.2.2", timedelta(hours=25))
        self.assertIn("1.2.2", error)
        self.assertIn("1.2.3 25h ago", error)

    def test_lag_equal_to_the_window_is_tolerated(self):
        self.assertIsNone(self.check("1.2.2", timedelta(hours=24)))
        self.assertIsNotNone(self.check("1.2.2", timedelta(hours=24, seconds=1)))

    def test_error_states_lag_and_limit_in_hours(self):
        # Long enough that an hour of 3599 or 3601 seconds changes the result.
        error = self.check("1.2.2", timedelta(hours=7201), max_lag=timedelta(hours=7200))
        self.assertIn("1.2.3 7201h ago (limit 7200h)", error)

    def test_releases_older_than_the_committed_one_are_not_missing(self):
        newest = release()
        releases = [newest, release(tag_name="v1.2.2"), release(tag_name="v1.2.1")]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bluefin-cli.json"
            path.write_text(json.dumps({"version": "1.2.2"}), encoding="utf-8")
            self.assertEqual(unpublished_releases(path, releases), [newest])

    def test_missing_manifest_past_window_fails(self):
        self.assertIn("at nothing", self.check(None, timedelta(hours=25)))

    def test_old_unpublished_release_fails_despite_fresh_latest(self):
        older = release(tag_name="v1.2.2", published_at="2026-11-15T12:00:00Z")
        newest = release(published_at="2026-11-18T10:00:00Z")
        error = self.check(None, timedelta(hours=0), [newest, older])
        self.assertIn("1.2.2", error)
        self.assertIn("2 release(s)", error)

    def test_only_fresh_release_unpublished_is_tolerated(self):
        older = release(tag_name="v1.2.2", published_at="2026-11-15T12:00:00Z")
        newest = release(published_at="2026-11-18T10:00:00Z")
        self.assertIsNone(self.check("1.2.2", timedelta(hours=0), [newest, older]))


class DriftTests(unittest.TestCase):
    def check(self, text):
        expected = build_manifest(release(), parse_checksums(CHECKSUMS))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bluefin-cli.json"
            path.write_text(text, encoding="utf-8")
            return drift_error(path, expected)

    def generated(self):
        return build_manifest(release(), parse_checksums(CHECKSUMS))

    def test_render_writes_four_space_indent_and_literal_unicode(self):
        self.assertEqual(render({"a": "\u2014"}), '{\n    "a": "\u2014"\n}\n')

    def test_generated_file_has_no_drift(self):
        self.assertIsNone(self.check(render(self.generated())))

    def test_changed_hash_at_the_same_version_is_drift(self):
        manifest = self.generated()
        manifest["architecture"]["arm64"]["hash"] = "e" * 64
        error = self.check(render(manifest))
        self.assertIn("architecture", error)
        self.assertNotIn("version", error.split("differs in:")[1])

    def test_added_field_is_drift(self):
        manifest = self.generated() | {"post_install": ["calc.exe"]}
        self.assertIn("post_install", self.check(render(manifest)))

    def test_second_copy_of_a_key_is_drift(self):
        # json.loads keeps the last copy of a repeated key, so the parsed
        # manifest equals the generated one; only the text shows the change.
        text = render(self.generated()).replace(
            '"bin": "bluefin-cli.exe",', '"bin": "other.exe",\n    "bin": "bluefin-cli.exe",'
        )
        self.assertEqual(json.loads(text), self.generated())
        self.assertIn("text only", self.check(text))

    def test_text_that_is_not_json_is_drift(self):
        self.assertIsNotNone(self.check("not json"))


class FetchTests(unittest.TestCase):
    def fetch(self, url, token):
        env = {"GITHUB_TOKEN": token} if token else {}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch(
            "urllib.request.urlopen"
        ) as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = b"body"
            body = update_manifest._fetch(url, "text/plain")
        return body, urlopen.call_args.args[0], urlopen.call_args.kwargs["timeout"]

    def test_token_authenticates_api_calls(self):
        body, request, timeout = self.fetch("https://api.github.com/repos/x/y", "secret")
        self.assertEqual(body, b"body")
        self.assertEqual(timeout, 60)
        self.assertEqual(request.get_header("Authorization"), "Bearer secret")
        self.assertEqual(request.get_header("Accept"), "text/plain")

    def test_token_is_not_sent_to_release_asset_hosts(self):
        _, request, _ = self.fetch("https://github.com/tuna-os/bluefin-cli/x.txt", "secret")
        self.assertIsNone(request.get_header("Authorization"))

    def test_no_token_means_no_authorization_header(self):
        _, request, _ = self.fetch("https://api.github.com/repos/x/y", None)
        self.assertIsNone(request.get_header("Authorization"))

    def test_latest_release_and_stable_list_use_the_producer_api(self):
        with mock.patch.object(update_manifest, "_fetch", return_value=b"{}") as fetch:
            update_manifest.fetch_latest_release()
        self.assertEqual(
            fetch.call_args.args[0],
            "https://api.github.com/repos/tuna-os/bluefin-cli/releases/latest",
        )

    def test_stable_releases_drop_drafts_and_prereleases(self):
        listing = [
            release(tag_name="v1.2.5", draft=True),
            release(tag_name="v1.2.4", prerelease=True),
            release(),
        ]
        with mock.patch.object(
            update_manifest, "_fetch", return_value=json.dumps(listing).encode()
        ):
            stable = update_manifest.fetch_stable_releases()
        self.assertEqual([r["tag_name"] for r in stable], ["v1.2.3"])


class MainTests(unittest.TestCase):
    def run_main(self, *argv, latest=None, stable=None, checksums=CHECKSUMS):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(
            update_manifest, "fetch_latest_release", return_value=latest or release()
        ), mock.patch.object(
            update_manifest, "fetch_stable_releases", return_value=stable or [release()]
        ), mock.patch.object(
            update_manifest, "_fetch", return_value=checksums.encode()
        ), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = update_manifest.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_writes_a_valid_manifest_creating_the_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "new" / "bucket" / "bluefin-cli.json"
            code, out, _ = self.run_main("--output", str(path))
            self.assertEqual(code, 0)
            self.assertIn("for bluefin-cli 1.2.3", out)
            self.assertEqual(json.loads(path.read_text())["version"], "1.2.3")
            self.assertTrue(path.read_text().endswith("}\n"))
            self.assertEqual(validate_manifest(path), [])

    def test_release_missing_a_digest_exits_1_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bluefin-cli.json"
            code, _, err = self.run_main("--output", str(path), checksums="")
            self.assertEqual(code, 1)
            self.assertIn(AMD64, err)
            self.assertFalse(path.exists())

    def test_invalid_generated_manifest_exits_1(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bluefin-cli.json"
            with mock.patch.object(
                update_manifest, "validate_manifest", return_value=["bad manifest"]
            ):
                code, _, err = self.run_main("--output", str(path))
            self.assertEqual(code, 1)
            self.assertIn("bad manifest", err)

    def test_freshness_check_writes_nothing_and_reports_current(self):
        published = render(build_manifest(release(), parse_checksums(CHECKSUMS)))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bluefin-cli.json"
            path.write_text(published, encoding="utf-8")
            code, out, _ = self.run_main("--output", str(path), "--check-freshness")
            self.assertEqual(code, 0)
            self.assertIn("is current with", out)
            self.assertEqual(path.read_text(encoding="utf-8"), published)

    def test_freshness_check_fails_when_the_current_version_has_another_download(self):
        # Same version as the newest release, so the version comparison is
        # satisfied, and a URL and digest the validator accepts.
        tampered = build_manifest(release(), parse_checksums(CHECKSUMS))
        tampered["architecture"]["64bit"] = {
            "url": f"https://example.invalid/{AMD64}",
            "hash": "e" * 64,
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bluefin-cli.json"
            path.write_text(render(tampered), encoding="utf-8")
            self.assertEqual(validate_manifest(path), [])
            code, out, err = self.run_main("--output", str(path), "--check-freshness")
            self.assertEqual(code, 1)
            self.assertNotIn("is current with", out)
            self.assertIn("architecture", err)
            self.assertEqual(path.read_text(encoding="utf-8"), render(tampered))

    def test_freshness_check_fails_when_lag_exceeds_the_window(self):
        old = release(published_at="2020-01-01T00:00:00Z")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bluefin-cli.json"
            path.write_text(json.dumps({"version": "1.2.2"}), encoding="utf-8")
            code, _, err = self.run_main(
                "--output", str(path), "--check-freshness", stable=[old]
            )
        self.assertEqual(code, 1)
        self.assertIn("Error:", err)
        self.assertIn("unpublished", err)

    def test_freshness_check_tolerates_lag_inside_a_widened_window(self):
        old = release(published_at="2020-01-01T00:00:00Z")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bluefin-cli.json"
            path.write_text(json.dumps({"version": "1.2.2"}), encoding="utf-8")
            code, out, _ = self.run_main(
                "--output", str(path), "--check-freshness",
                "--max-lag-hours", "100000", stable=[old],
            )
        self.assertEqual(code, 0)
        self.assertIn("behind", out)
        self.assertIn("100000h window", out)

    def test_freshness_check_allows_24_hours_by_default(self):
        with mock.patch.object(update_manifest, "freshness_error", return_value="stale") as check:
            code, _, _ = self.run_main("--check-freshness")
        self.assertEqual(code, 1)
        self.assertEqual(check.call_args.args[3], timedelta(hours=24))

    def test_freshness_check_compares_with_the_newest_release(self):
        older = release(tag_name="v1.2.2", assets=[])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bluefin-cli.json"
            path.write_text(
                render(build_manifest(release(), parse_checksums(CHECKSUMS))), encoding="utf-8"
            )
            code, out, err = self.run_main(
                "--output", str(path), "--check-freshness", stable=[release(), older]
            )
        self.assertEqual(code, 0, err)
        self.assertIn("is current with tuna-os/bluefin-cli v1.2.3.", out)

    def test_help_describes_the_script(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            update_manifest.main(["--help"])
        self.assertIn("Generate bucket/bluefin-cli.json", out.getvalue())

    def test_freshness_check_fails_when_there_are_no_stable_releases(self):
        with mock.patch.object(update_manifest, "fetch_stable_releases", return_value=[]):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = update_manifest.main(["--check-freshness"])
        self.assertEqual(code, 1)
        self.assertIn("Error: no stable releases", err.getvalue())


class MalformedCommittedManifestTests(unittest.TestCase):
    RELEASES = [
        {"tag_name": "v1.2.3", "published_at": "2026-01-01T00:00:00Z"},
    ]

    def check(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bluefin-cli.json"
            path.write_text(text, encoding="utf-8")
            now = datetime(2026, 1, 10, tzinfo=timezone.utc)
            return (
                unpublished_releases(path, self.RELEASES),
                freshness_error(path, self.RELEASES, now, timedelta(hours=1)),
            )

    def test_not_an_object(self):
        missing, error = self.check("[]")
        self.assertEqual(len(missing), 1)
        self.assertIn("not a JSON object", error)

    def test_invalid_json(self):
        _, error = self.check("{bad")
        self.assertIn("not readable JSON", error)

    def test_missing_version(self):
        missing, error = self.check("{}")
        self.assertEqual(len(missing), 1)
        self.assertIn("unpublished", error)


class MainFetchErrorTests(unittest.TestCase):
    def run_main(self, fetch, extra=()):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "bluefin-cli.json"
            err = io.StringIO()
            with mock.patch.object(update_manifest, "_fetch", fetch), \
                    contextlib.redirect_stderr(err):
                code = update_manifest.main(["--output", str(out), *extra])
        return code, err.getvalue()

    def test_http_error(self):
        import urllib.error

        def fetch(url, accept):
            raise urllib.error.HTTPError(url, 403, "rate limited", {}, None)

        for extra in ((), ("--check-freshness",)):
            code, err = self.run_main(fetch, extra)
            self.assertEqual(code, 1)
            self.assertIn("Error:", err)

    def test_incomplete_read(self):
        def fetch(url, accept):
            raise http.client.IncompleteRead(b"x", 10)

        for extra in ((), ("--check-freshness",)):
            code, err = self.run_main(fetch, extra)
            self.assertEqual(code, 1)
            self.assertIn("Error:", err)

    def test_invalid_json(self):
        code, err = self.run_main(lambda url, accept: b"<html>")
        self.assertEqual(code, 1)
        self.assertIn("Error:", err)

    def test_non_utf8_checksums(self):
        release = {
            "tag_name": "v1.2.3",
            "assets": [{
                "name": update_manifest.CHECKSUMS_ASSET,
                "browser_download_url": "https://example.com/checksums.txt",
            }],
        }

        def fetch(url, accept):
            if url.startswith("https://api.github.com/"):
                return json.dumps(release).encode()
            return b"\xff\xfe\x00"

        code, err = self.run_main(fetch)
        self.assertEqual(code, 1)
        self.assertIn("Error:", err)

    def test_asset_without_download_url(self):
        with self.assertRaises(PublicationError):
            update_manifest.asset_url({"assets": [{"name": "x"}]}, "x")


class MainPayloadShapeTests(unittest.TestCase):
    """Wrong-typed API JSON is reported as an error line, never a traceback."""

    MODES = ((), ("--check-freshness",))

    def assert_error(self, payload, expected, extra=(), committed=None):
        body = json.dumps(payload).encode()
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "bluefin-cli.json"
            if committed:
                out.write_text(committed, encoding="utf-8")
            with mock.patch.object(update_manifest, "_fetch", lambda url, accept: body), \
                    contextlib.redirect_stderr(err):
                code = update_manifest.main(["--output", str(out), *extra])
            self.assertEqual(out.read_text(encoding="utf-8") if out.exists() else None, committed)
        self.assertEqual(code, 1)
        self.assertIn("Error:", err.getvalue())
        self.assertIn(expected, err.getvalue())

    def test_payloads_from_the_report(self):
        cases = (
            ({"message": "x"}, "no asset", "not a list"),
            (None, "not a JSON object", "not a list"),
            ({"tag_name": "v1", "assets": None}, "assets is not a list", "not a list"),
            ([1], "not a JSON object", "not a JSON object"),
        )
        for payload, generate, check in cases:
            for extra, expected in zip(self.MODES, (generate, check)):
                with self.subTest(payload=payload, extra=extra):
                    self.assert_error(payload, expected, extra)

    def test_wrong_typed_assets(self):
        for assets, expected in (
            (None, "assets is not a list"),
            ({}, "assets is not a list"),
            ([1], "asset that is not a JSON object"),
        ):
            bad = release(assets=assets)
            for extra, payload in zip(self.MODES, (bad, [bad])):
                with self.subTest(assets=assets, extra=extra):
                    # A current manifest makes check mode go on to read the assets.
                    self.assert_error(payload, expected, extra, '{"version": "1.2.3"}')

    def test_unusable_published_at(self):
        missing = release()
        del missing["published_at"]
        for bad in (
            missing,
            release(published_at=None),
            release(published_at=7),
            release(published_at="2026-11-18T12:00:00"),
        ):
            # Generate mode never reads published_at; without assets it fails anyway.
            for extra, payload in zip(self.MODES, (bad | {"assets": None}, [bad])):
                with self.subTest(published_at=bad.get("published_at"), extra=extra):
                    expected = "published_at" if extra else "assets is not a list"
                    self.assert_error(payload, expected, extra)

    def test_max_lag_hours_out_of_range(self):
        for value in ("inf", "-inf", "nan", "1e300"):
            for extra in self.MODES:
                with self.subTest(value=value, extra=extra):
                    self.assert_error(
                        [release()] if extra else release(),
                        "--max-lag-hours",
                        (*extra, f"--max-lag-hours={value}"),
                    )


if __name__ == "__main__":
    unittest.main()
