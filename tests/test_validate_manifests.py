import json
import string
import tempfile
import unittest
from pathlib import Path

from scripts.update_manifest import build_manifest, parse_checksums
from scripts.validate_manifests import main, validate_manifest


SHA256_A = "sha256:" + "a" * 64
SHA256_B = "sha256:" + "b" * 64
SHA512 = "sha512:" + "c" * 128

VALID = {
    "version": "1.2.3",
    "description": "Example tool",
    "homepage": "https://example.com",
    "license": "Apache-2.0",
    "url": "https://example.com/tool.zip",
    "hash": SHA256_A,
    "bin": "tool.exe",
}


class PublishedBucketTests(unittest.TestCase):
    def test_committed_bucket_publishes_bluefin_cli(self):
        bucket = Path(__file__).resolve().parents[1] / "bucket"
        self.assertTrue((bucket / "bluefin-cli.json").is_file())
        self.assertEqual(main(bucket, allow_empty=False), 0)


class ManifestValidationTests(unittest.TestCase):
    def write_manifest(self, root: Path, manifest=VALID) -> Path:
        path = root / "tool.json"
        path.write_text(json.dumps(manifest), encoding="utf-8")
        return path

    def test_valid_top_level_download(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(validate_manifest(self.write_manifest(Path(directory))), [])

    def test_valid_architecture_downloads(self):
        manifest = VALID | {
            "architecture": {
                "32bit": {"url": "https://example.com/x86.zip", "hash": SHA256_B},
                "64bit": {"url": "https://example.com/x64.zip", "hash": SHA256_A},
                "arm64": {"url": "https://example.com/arm64.zip", "hash": SHA512},
            }
        }
        manifest.pop("url")
        manifest.pop("hash")
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(validate_manifest(self.write_manifest(Path(directory), manifest)), [])

    def test_rejects_unsupported_architecture_names(self):
        for architecture in ("amd64", "x86_64", "aarch64"):
            with self.subTest(architecture=architecture), tempfile.TemporaryDirectory() as directory:
                manifest = VALID | {
                    "architecture": {
                        architecture: {
                            "url": "https://example.com/tool.zip",
                            "hash": SHA256_A,
                        }
                    }
                }
                manifest.pop("url")
                manifest.pop("hash")

                errors = validate_manifest(self.write_manifest(Path(directory), manifest))

                self.assertTrue(
                    any(
                        f"architecture.{architecture}: unsupported architecture" in error
                        for error in errors
                    )
                )

    def test_reports_invalid_json(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "broken.json"
            path.write_text("{", encoding="utf-8")
            self.assertIn("invalid JSON", validate_manifest(path)[0])

    def test_reports_non_dict_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "list.json"
            path.write_text("[]", encoding="utf-8")
            self.assertIn("must be a JSON object", validate_manifest(path)[0])

    def test_reports_missing_contract_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            errors = validate_manifest(self.write_manifest(Path(directory), {}))
            self.assertTrue(any("missing non-empty version" in error for error in errors))
            self.assertTrue(any("expected one of" in error for error in errors))
            self.assertTrue(any("missing url" in error for error in errors))

    def errors_for(self, **overrides):
        manifest = {key: value for key, value in VALID.items() if key != "bin"}
        manifest.update(overrides)
        with tempfile.TemporaryDirectory() as directory:
            return validate_manifest(self.write_manifest(Path(directory), manifest))

    def test_rejects_unusable_bin_values(self):
        for value in (None, "", [], {}, 0, False, [""], [[]], [[""]], [1], ["a.exe", None], {"a": "b"}):
            with self.subTest(bin=value):
                errors = self.errors_for(bin=value)
                self.assertTrue(any("expected one of bin, shortcuts, installer" in e for e in errors))
                self.assertTrue(any("bin must be" in e for e in errors))

    def test_rejects_null_bin_with_empty_shortcuts(self):
        errors = self.errors_for(bin=None, shortcuts=[])
        self.assertTrue(any("expected one of bin, shortcuts, installer" in e for e in errors))

    def test_rejects_unusable_shortcuts_values(self):
        for value in (None, "", [], {}, 0, False, [[]], [""], [["tool.exe", ""]], [["tool.exe", 1]]):
            with self.subTest(shortcuts=value):
                errors = self.errors_for(shortcuts=value)
                self.assertTrue(any("expected one of bin, shortcuts, installer" in e for e in errors))
                self.assertTrue(any("shortcuts must be" in e for e in errors))

    def test_rejects_unusable_installer_values(self):
        for value in (None, "", [], {}, 0, False, "setup.exe"):
            with self.subTest(installer=value):
                errors = self.errors_for(installer=value)
                self.assertTrue(any("expected one of bin, shortcuts, installer" in e for e in errors))
                self.assertTrue(any("installer must be" in e for e in errors))

    def arch_errors(self, *entries, **top_level):
        download = {"url": "https://example.com/tool.zip", "hash": SHA256_A}
        architecture = {
            name: download | entry for name, entry in zip(("64bit", "arm64"), entries)
        }
        return self.errors_for(architecture=architecture, **top_level)

    def test_accepts_install_entries_set_in_every_architecture(self):
        for entry in (
            {"bin": "a.exe"},
            {"shortcuts": [["a.exe", "A"]]},
            {"installer": {"file": "setup.exe"}},
        ):
            with self.subTest(entry=entry):
                self.assertEqual(self.arch_errors(entry), [])
                self.assertEqual(self.arch_errors(entry, {"bin": "b.exe"}), [])

    def test_rejects_architecture_without_install_entry(self):
        errors = self.arch_errors({"bin": "a.exe"}, {})
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("expected one of bin, shortcuts, installer", errors[0])

    def test_rejects_unusable_per_architecture_install_values(self):
        for field, value in (
            ("bin", []),
            ("bin", ""),
            ("shortcuts", []),
            ("installer", ""),
        ):
            with self.subTest(field=field, value=value):
                errors = self.arch_errors({field: value})
                self.assertTrue(any(f"architecture.64bit: {field} must be" in e for e in errors))
                self.assertTrue(any("expected one of" in e for e in errors))
                errors = self.arch_errors({field: value}, bin="tool.exe")
                self.assertEqual(len(errors), 1, errors)
                self.assertIn(f"architecture.64bit: {field} must be", errors[0])

    def test_rejects_malformed_install_field_next_to_a_usable_one(self):
        errors = self.errors_for(bin="tool.exe", shortcuts=[])
        self.assertTrue(any("shortcuts must be" in e for e in errors))
        self.assertFalse(any("expected one of" in e for e in errors))

    def test_accepts_usable_install_entries(self):
        for field, value in (
            ("bin", "tool.exe"),
            ("bin", ["tool.exe", ["other.exe", "alias", "--flag"]]),
            ("shortcuts", [["tool.exe", "Tool"]]),
            ("installer", {"file": "setup.exe", "args": ["/S"]}),
        ):
            with self.subTest(field=field, value=value):
                self.assertEqual(self.errors_for(**{field: value}), [])

    def test_rejects_short_and_long_shortcuts_and_empty_installers(self):
        for field, value in (
            ("shortcuts", [["a.exe"]]),
            ("shortcuts", [["a.exe", "A", "-x", "a.ico", "extra"]]),
            ("shortcuts", [["a.exe", "A"], ["b.exe"]]),
            ("installer", {"foo": 1}),
            ("installer", {"keep": True}),
            ("installer", {"file": ""}),
            ("installer", {"args": []}),
            ("installer", {"script": [""]}),
            ("installer", {"script": 1}),
        ):
            for errors, location in (
                (self.errors_for(**{field: value}), f": {field} must be"),
                (self.arch_errors({field: value}), f"architecture.64bit: {field} must be"),
            ):
                with self.subTest(field=field, value=value, location=location):
                    self.assertTrue(any(location in e for e in errors), errors)
                    self.assertTrue(any("expected one of" in e for e in errors), errors)

    def test_accepts_minimal_shortcuts_and_installers(self):
        for field, value in (
            ("shortcuts", [["a.exe", "A"]]),
            ("shortcuts", [["a.exe", "A", "-x", "a.ico"]]),
            ("installer", {"file": "setup.exe"}),
            ("installer", {"args": "/S"}),
            ("installer", {"args": ["/S"]}),
            ("installer", {"script": "echo hi"}),
            ("installer", {"script": ["echo hi"], "keep": True}),
        ):
            with self.subTest(field=field, value=value):
                self.assertEqual(self.errors_for(**{field: value}), [])
                self.assertEqual(self.arch_errors({field: value}), [])

    def test_reports_mismatched_download_lists(self):
        manifest = VALID | {"url": ["https://example.com/a.zip", "https://example.com/b.zip"], "hash": [SHA256_A]}
        with tempfile.TemporaryDirectory() as directory:
            errors = validate_manifest(self.write_manifest(Path(directory), manifest))
            self.assertTrue(any("equal length" in error for error in errors))

    def test_valid_list_urls_and_hashes(self):
        manifest = VALID | {
            "url": ["https://example.com/a.zip", "https://example.com/b.zip"],
            "hash": [SHA256_A, SHA256_B],
        }
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(validate_manifest(self.write_manifest(Path(directory), manifest)), [])

    def test_reports_invalid_url_in_list(self):
        manifest = VALID | {
            "url": ["ftp://example.com/a.zip"],
            "hash": [SHA256_A],
        }
        with tempfile.TemporaryDirectory() as directory:
            errors = validate_manifest(self.write_manifest(Path(directory), manifest))
            self.assertTrue(any("url must contain valid https URLs" in error for error in errors))

    def test_reports_invalid_url_scheme(self):
        manifest = VALID | {"url": "ftp://example.com/tool.zip"}
        with tempfile.TemporaryDirectory() as directory:
            errors = validate_manifest(self.write_manifest(Path(directory), manifest))
            self.assertTrue(any("valid https URL" in error for error in errors))

    def test_reports_http_scheme_rejected(self):
        manifest = VALID | {"url": "http://example.com/tool.zip"}
        with tempfile.TemporaryDirectory() as directory:
            errors = validate_manifest(self.write_manifest(Path(directory), manifest))
            self.assertTrue(any("valid https URL" in error for error in errors))


    def test_rejects_urls_that_only_resemble_https(self):
        for url in ("https:/example.com/a.zip", "https.example.com/a.zip",
                    "ftp://example.com/?u=https://example.com/a.zip", "", 7,
                    "https://", "https:///a.zip", "https://  /a.zip",
                    "https://:443/a.zip", "https://[/a.zip",
                    "https://example.com/a b.zip", "https://example.com/a.zip\n"):
            for manifest in (VALID | {"url": url}, VALID | {"url": [url], "hash": [SHA256_A]}):
                with self.subTest(url=manifest["url"]), tempfile.TemporaryDirectory() as directory:
                    errors = validate_manifest(self.write_manifest(Path(directory), manifest))
                    self.assertTrue(any("valid https URL" in error for error in errors), errors)

    def test_rejects_bad_port_control_characters_and_backslash(self):
        # Scoop cannot download these, or (backslash) reads another host than
        # urlsplit does.
        for url in ("https://example.com:abc/a", "https://example.com:99999/a",
                    "https://exa\x00mple.com/a", "https://\x7f/a",
                    "https://example.com\\@evil.com/a"):
            single = {"url": url, "hash": SHA256_A}
            listed = {"url": [url], "hash": [SHA256_A]}
            for manifest in (
                VALID | single,
                VALID | listed,
                {k: v for k, v in VALID.items() if k not in ("url", "hash")}
                | {"architecture": {"64bit": single}},
            ):
                with self.subTest(url=url, manifest=manifest), tempfile.TemporaryDirectory() as directory:
                    errors = validate_manifest(self.write_manifest(Path(directory), manifest))
                    self.assertTrue(any("valid https URL" in error for error in errors), errors)

    def test_accepts_explicit_port(self):
        url = "https://example.com:8443/a.zip"
        for manifest in (
            VALID | {"url": url},
            VALID | {"url": [url], "hash": [SHA256_A]},
            {k: v for k, v in VALID.items() if k not in ("url", "hash")}
            | {"architecture": {"64bit": {"url": url, "hash": SHA256_A}}},
        ):
            with self.subTest(manifest=manifest), tempfile.TemporaryDirectory() as directory:
                self.assertEqual(validate_manifest(self.write_manifest(Path(directory), manifest)), [])

    def test_reports_more_hashes_than_urls(self):
        manifest = VALID | {"url": ["https://example.com/a.zip"], "hash": [SHA256_A, SHA256_B]}
        with tempfile.TemporaryDirectory() as directory:
            errors = validate_manifest(self.write_manifest(Path(directory), manifest))
            self.assertTrue(any("equal length" in error for error in errors), errors)

    def test_accepts_a_digest_that_uses_every_hex_character(self):
        digest = ("0123456789abcdefABCDEF" * 3)[:64]
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_manifest(Path(directory), VALID | {"hash": digest})
            self.assertEqual(validate_manifest(path), [])

    def test_accepts_a_version_that_uses_every_allowed_character(self):
        version = string.ascii_letters + string.digits + ".-+_"
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_manifest(Path(directory), VALID | {"version": version})
            self.assertEqual(validate_manifest(path), [])

    def test_accepts_a_bare_sha256_digest(self):
        manifest = VALID | {"hash": "a" * 64}
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(validate_manifest(self.write_manifest(Path(directory), manifest)), [])

    def test_rejects_collision_broken_hash_algorithms(self):
        for digest in ("md5:" + "a" * 32, "sha1:" + "a" * 40):
            with self.subTest(hash=digest), tempfile.TemporaryDirectory() as directory:
                manifest = VALID | {"hash": digest}
                errors = validate_manifest(self.write_manifest(Path(directory), manifest))
                self.assertTrue(any("is not accepted" in error for error in errors))

    def test_rejects_malformed_digest_bodies(self):
        for digest in ("sha256:abc", "sha256:" + "z" * 64, "sha512:" + "a" * 64,
                       "sha256:" + "a" * 65):
            with self.subTest(hash=digest), tempfile.TemporaryDirectory() as directory:
                manifest = VALID | {"hash": digest}
                errors = validate_manifest(self.write_manifest(Path(directory), manifest))
                self.assertTrue(any("hex characters" in error for error in errors))

    def test_rejects_weak_hash_in_list_and_architecture_entries(self):
        listed = VALID | {
            "url": ["https://example.com/a.zip"],
            "hash": ["md5:" + "a" * 32],
        }
        with tempfile.TemporaryDirectory() as directory:
            errors = validate_manifest(self.write_manifest(Path(directory), listed))
            self.assertTrue(any("hash[0]" in error and "is not accepted" in error for error in errors))

        per_arch = VALID | {
            "architecture": {"64bit": {"url": "https://example.com/x64.zip", "hash": "sha1:" + "a" * 40}}
        }
        per_arch.pop("url")
        per_arch.pop("hash")
        with tempfile.TemporaryDirectory() as directory:
            errors = validate_manifest(self.write_manifest(Path(directory), per_arch))
            self.assertTrue(any("architecture.64bit" in error and "is not accepted" in error for error in errors))


    def test_reports_missing_hash_and_invalid_hash(self):
        manifest_no_hash = VALID.copy()
        manifest_no_hash.pop("hash")
        with tempfile.TemporaryDirectory() as directory:
            errors = validate_manifest(self.write_manifest(Path(directory), manifest_no_hash))
            self.assertTrue(any("missing hash" in error for error in errors))

        manifest_empty_hash = VALID | {"hash": ""}
        with tempfile.TemporaryDirectory() as directory:
            errors = validate_manifest(self.write_manifest(Path(directory), manifest_empty_hash))
            self.assertTrue(any("hash must be a non-empty string" in error for error in errors))

    def test_reports_invalid_architecture_configurations(self):
        manifest_empty_arch = VALID | {"architecture": {}}
        manifest_empty_arch.pop("url")
        manifest_empty_arch.pop("hash")
        with tempfile.TemporaryDirectory() as directory:
            errors = validate_manifest(self.write_manifest(Path(directory), manifest_empty_arch))
            self.assertTrue(any("must be a non-empty object" in error for error in errors))

        manifest_invalid_arch_download = VALID | {"architecture": {"64bit": "invalid"}}
        manifest_invalid_arch_download.pop("url")
        manifest_invalid_arch_download.pop("hash")
        with tempfile.TemporaryDirectory() as directory:
            errors = validate_manifest(self.write_manifest(Path(directory), manifest_invalid_arch_download))
            self.assertTrue(any("must be an object" in error for error in errors))

    def test_validates_top_level_download_next_to_architecture(self):
        # Scoop falls back to the top-level url for an architecture the
        # manifest does not list, so that url needs the same checks.
        per_arch = {"64bit": {"url": "https://example.com/x64.zip", "hash": SHA256_A}}
        cases = {
            "valid https URL": {"url": "http://example.com/x86.zip", "hash": SHA256_B},
            "missing hash": {"url": "https://example.com/x86.zip"},
            "is not accepted": {"url": "https://example.com/x86.zip", "hash": "md5:" + "a" * 32},
            "missing url": {"hash": SHA256_B},
        }
        for expected, top_level in cases.items():
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as directory:
                manifest = {k: v for k, v in VALID.items() if k not in ("url", "hash")}
                manifest |= {"architecture": per_arch} | top_level
                errors = validate_manifest(self.write_manifest(Path(directory), manifest))
                self.assertTrue(any(expected in error for error in errors), errors)

    def test_accepts_valid_top_level_download_next_to_architecture(self):
        manifest = VALID | {
            "architecture": {"64bit": {"url": "https://example.com/x64.zip", "hash": SHA256_B}}
        }
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(validate_manifest(self.write_manifest(Path(directory), manifest)), [])

    def test_rejects_keys_scoop_reads_in_another_case(self):
        # PowerShell reads "Architecture" as "architecture"; the validator must
        # not accept a manifest whose download fields it cannot see.
        unchecked = {"64bit": {"url": "http://example.com/other.zip"}}
        cases = {
            "Architecture": VALID | {"Architecture": unchecked},
            "ARCHITECTURE": VALID | {"ARCHITECTURE": {"amd64": unchecked["64bit"]}},
            "arch\u0131tecture": VALID | {"arch\u0131tecture": unchecked},
            "URL": {k: v for k, v in VALID.items() if k not in ("url", "hash")}
            | {
                "architecture": {
                    "64bit": {
                        "url": "https://example.com/x64.zip",
                        "hash": SHA256_A,
                        "URL": "http://example.com/other.zip",
                    }
                }
            },
        }
        for key, manifest in cases.items():
            with self.subTest(key=key), tempfile.TemporaryDirectory() as directory:
                errors = validate_manifest(self.write_manifest(Path(directory), manifest))
                self.assertTrue(
                    any(f"key '{key}' must be lower-case ASCII" in error for error in errors),
                    errors,
                )

    def test_rejects_versions_that_turn_off_the_hash_check(self):
        # Scoop does not verify downloads when the version is "nightly", in
        # any letter case, so a manifest with a correct hash would install
        # unverified.
        cases = {
            "nightly": "skip the hash check",
            "Nightly": "skip the hash check",
            "NIGHTLY": "skip the hash check",
            "n\u0131ghtly": "only ASCII",
            "nightly\u200b": "only ASCII",
            "1.0 beta": "only ASCII",
        }
        for version, expected in cases.items():
            with self.subTest(version=version), tempfile.TemporaryDirectory() as directory:
                manifest = VALID | {"version": version}
                errors = validate_manifest(self.write_manifest(Path(directory), manifest))
                self.assertTrue(any(expected in error for error in errors), errors)

    def test_accepts_release_and_dated_nightly_versions(self):
        for version in ("0.10.6", "1.2.3-rc.1+build_5", "nightly-20261118"):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as directory:
                manifest = VALID | {"version": version}
                self.assertEqual(validate_manifest(self.write_manifest(Path(directory), manifest)), [])

    def test_main_validates_manifests_scoop_can_find(self):
        # Scoop searches the bucket recursively and Windows ignores suffix case.
        for relative in ("nested/bad.json", "bad.JSON"):
            with self.subTest(path=relative), tempfile.TemporaryDirectory() as directory:
                bucket = Path(directory) / "bucket"
                (bucket / relative).parent.mkdir(parents=True)
                self.write_manifest(bucket, VALID)
                (bucket / relative).write_text("{}", encoding="utf-8")
                self.assertEqual(main(bucket), 1)

    def test_main_ignores_files_that_are_not_json(self):
        with tempfile.TemporaryDirectory() as directory:
            bucket = Path(directory)
            self.write_manifest(bucket)
            (bucket / "notes.txt").write_text("not a manifest", encoding="utf-8")
            self.assertEqual(main(bucket), 0)

    def test_empty_bucket_is_valid_during_repository_bootstrap(self):
        with tempfile.TemporaryDirectory() as directory:
            bucket = Path(directory) / "bucket"
            bucket.mkdir()
            # Default allow_empty=True allows bootstrap phase
            self.assertEqual(main(bucket), 0)

    def test_empty_bucket_fails_with_forbid_empty_flag(self):
        with tempfile.TemporaryDirectory() as directory:
            bucket = Path(directory) / "bucket"
            bucket.mkdir()
            # Explicit forbid_empty=False (via allow_empty=False) fails
            self.assertEqual(main(bucket, allow_empty=False), 1)

    def test_missing_bucket_directory_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            bucket = Path(directory) / "nonexistent" / "bucket"
            # Missing directory always fails regardless of allow_empty
            self.assertEqual(main(bucket, allow_empty=True), 1)

    def test_main_validates_manifests_in_bucket_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            bucket = Path(directory) / "bucket"
            bucket.mkdir()
            self.write_manifest(bucket, VALID)
            self.assertEqual(main(bucket), 0)

    def test_main_returns_error_code_on_validation_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            bucket = Path(directory) / "bucket"
            bucket.mkdir()
            (bucket / "bad.json").write_text("{}", encoding="utf-8")
            self.assertEqual(main(bucket), 1)

    def test_validator_can_fail_on_known_bad_manifest(self):
        """Fixture test: ensure validator reports errors on invalid manifests."""
        bad_manifests = [
            ({}, "missing required fields"),
            ({"version": "1.0", "description": "Bad", "homepage": "https://example.com", "license": "MIT"}, "missing url/hash/bin"),
            (
                {
                    "version": "1.0",
                    "description": "Bad",
                    "homepage": "https://example.com",
                    "license": "MIT",
                    "url": "http://example.com/tool.zip",  # Invalid HTTP scheme
                    "hash": SHA256_A,
                    "bin": "tool.exe",
                },
                "invalid http scheme",
            ),
        ]
        for manifest, test_case in bad_manifests:
            with self.subTest(test_case=test_case), tempfile.TemporaryDirectory() as directory:
                errors = validate_manifest(self.write_manifest(Path(directory), manifest))
                self.assertGreater(len(errors), 0, f"Expected errors for {test_case}")


class AutoupdateValidationTests(unittest.TestCase):
    def errors(self, autoupdate) -> list[str]:
        manifest = VALID | {"autoupdate": autoupdate}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tool.json"
            path.write_text(json.dumps(manifest), encoding="utf-8")
            return validate_manifest(path)

    def test_accepts_placeholders_without_a_hash(self):
        for autoupdate in (
            {"url": "https://example.com/$version/tool.zip"},
            {"url": ["https://example.com/$version/a.zip", "https://example.com/b.zip"]},
            {"architecture": {"64bit": {"url": "https://example.com/$version/x.zip"}}},
            {"architecture": {"arm64": {"url": ["https://example.com/$version/x.zip"]}}},
            {"hash": {"url": "$baseurl/checksums.txt"}},
            {"hash": {"url": "https://example.com/$version/checksums.txt"}},
            {"hash": "literal"},
            {"hash": ["literal", {"url": "$baseurl/sums"}]},
            {"hash": {"url": "$url.sha256"}},
            {"hash": {"url": "$urlNoExt.sha256"}},
            {"hash": {"url": "https://example.com/$basename.sha256"}},
            {"hash": {"url": "https://example.com/$basenameNoExt.sha256"}},
            {"hash": {"url": "$baseurl/$majorVersion.$minorVersion/sums"}},
            {"url": "https://example.com/$dotVersion/$underscoreVersion/$dashVersion/x.zip"},
            {"url": "https://example.com/$cleanVersion/$matchHead/x.zip"},
            {"architecture": {"64bit": {"url": "https://example.com/x.zip",
                                        "hash": {"url": "$url.sha256"}}}},
            {"architecture": {"64bit": {"url": "https://example.com/x.zip",
                                        "hash": {"url": "$baseurl/sums"}}}},
        ):
            with self.subTest(autoupdate=autoupdate):
                self.assertEqual(self.errors(autoupdate), [])

    def test_rejects_http_empty_and_malformed_urls(self):
        for autoupdate in (
            {"url": "http://e.com/$version"},
            {"url": ""},
            {"url": []},
            {"url": ["https://e.com/ok", "http://e.com/bad"]},
            {"url": 7},
            {"url": "https://e.com/a b"},
            {"url": "$version/tool.zip"},
            {"url": "$baseurl/tool.zip"},
            {"architecture": {"64bit": {"url": "http://e.com/$version"}}},
            {"architecture": {"64bit": {"url": ""}}},
            {"architecture": {"64bit": {"url": ["http://e.com/$version"]}}},
            {"architecture": {"64bit": {"url": None}}},
            {"architecture": {"64bit": {"url": "https://e.com/x", "hash": {"url": "http://e.com/sums"}}}},
            {"hash": {"url": "http://e.com/$version/sums"}},
            {"hash": {"url": ""}},
            {"hash": {"url": 5}},
            {"hash": {"url": "http://e.com/$url.sha256"}},
            {"hash": {"url": "$basename.sha256"}},
            {"url": "$url.zip"},
            {"hash": [{"url": "http://e.com/sums"}]},
            {"architecture": {"64bit": {"url": "https://e.com/x",
                                        "hash": [{"url": "http://e.com/sums"}]}}},
        ):
            with self.subTest(autoupdate=autoupdate):
                errors = self.errors(autoupdate)
                self.assertEqual(len(errors), 1, errors)
                self.assertIn("autoupdate", errors[0])

    def test_rejects_wrong_typed_autoupdate(self):
        for autoupdate in ([], ["https://e.com/x"], "https://e.com/x", 3, None):
            with self.subTest(autoupdate=autoupdate):
                errors = self.errors(autoupdate)
                self.assertEqual(len(errors), 1, errors)
                self.assertIn("autoupdate must be an object", errors[0])

    def test_rejects_wrong_typed_nested_blocks(self):
        for autoupdate in (
            {"architecture": []},
            {"architecture": {}},
            {"architecture": {"64bit": "https://e.com/x"}},
            {"hash": 5},
            {"architecture": {"64bit": {"url": "https://e.com/x", "hash": 5}}},
        ):
            with self.subTest(autoupdate=autoupdate):
                errors = self.errors(autoupdate)
                self.assertEqual(len(errors), 1, errors)
                self.assertIn("autoupdate", errors[0])

    def test_rejects_upper_case_keys_in_hash_objects(self):
        for autoupdate in (
            {"hash": {"URL": "http://e.com/s"}},
            {"hash": [{"URL": "http://e.com/s"}]},
            {"hash": ["literal", {"Url": "https://e.com/s"}]},
            {"architecture": {"64bit": {"url": "https://e.com/x",
                                        "hash": {"URL": "http://e.com/s"}}}},
            {"architecture": {"64bit": {"url": "https://e.com/x",
                                        "hash": [{"URL": "http://e.com/s"}]}}},
        ):
            with self.subTest(autoupdate=autoupdate):
                errors = self.errors(autoupdate)
                self.assertEqual(len(errors), 1, errors)
                self.assertIn("key", errors[0])
                self.assertIn("lower-case", errors[0])

    def test_reports_an_upper_case_key_under_autoupdate_once(self):
        for autoupdate in (
            {"URL": "http://e.com/x"},
            {"Url": "https://e.com/x"},
            {"Architecture": {"64bit": {"url": "https://e.com/x"}}},
            {"Hash": "literal"},
            {"url": "https://e.com/x", "Extract_dir": "x"},
        ):
            with self.subTest(autoupdate=autoupdate):
                errors = self.errors(autoupdate)
                self.assertEqual(len(errors), 1, errors)
                self.assertIn("lower-case", errors[0])

    def test_reports_an_upper_case_key_in_an_architecture_entry_once(self):
        errors = self.errors({"architecture": {"64bit": {"URL": "http://e.com/x"}}})
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("key 'URL' must be lower-case ASCII", errors[0])

    def test_rejects_unsupported_architecture_names(self):
        for name in ("x64", "64BIT", "Arm64", "amd64", ""):
            with self.subTest(name=name):
                errors = self.errors({"architecture": {name: {"url": "https://e.com/x"}}})
                self.assertEqual(len(errors), 1, errors)
                self.assertIn(f"autoupdate.architecture.{name}", errors[0])
                self.assertIn("unsupported architecture", errors[0])

    def test_unsupported_architecture_is_reported_with_a_bad_url(self):
        errors = self.errors({"architecture": {"x64": {"url": "http://e.com/x"}}})
        self.assertEqual(len(errors), 2, errors)

    def test_accepts_every_supported_architecture(self):
        architecture = {
            name: {"url": f"https://e.com/$version/{name}.zip"}
            for name in ("32bit", "64bit", "arm64")
        }
        self.assertEqual(self.errors({"architecture": architecture}), [])

    def test_generated_manifest_validates_and_http_autoupdate_does_not(self):
        release = {
            "tag_name": "v1.2.3",
            "assets": [
                {"name": name, "browser_download_url": f"https://example.com/{name}"}
                for name in ("bluefin-cli_1.2.3_windows_amd64.zip", "bluefin-cli_1.2.3_windows_arm64.zip")
            ],
        }
        checksums = parse_checksums(
            f"{'a' * 64}  bluefin-cli_1.2.3_windows_amd64.zip\n"
            f"{'b' * 64}  bluefin-cli_1.2.3_windows_arm64.zip\n"
        )
        manifest = build_manifest(release, checksums)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bluefin-cli.json"
            path.write_text(json.dumps(manifest), encoding="utf-8")
            self.assertEqual(validate_manifest(path), [])
            url = manifest["autoupdate"]["architecture"]["64bit"]["url"]
            manifest["autoupdate"]["architecture"]["64bit"]["url"] = url.replace("https:", "http:")
            path.write_text(json.dumps(manifest), encoding="utf-8")
            self.assertEqual(len(validate_manifest(path)), 1)


class CheckverValidationTests(unittest.TestCase):
    def errors(self, checkver) -> list[str]:
        manifest = VALID | {"checkver": checkver}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tool.json"
            path.write_text(json.dumps(manifest), encoding="utf-8")
            return validate_manifest(path)

    def test_accepts_the_forms_scoop_documents(self):
        for checkver in (
            "github",
            "v([\\d.]+)",
            {"github": "https://github.com/tuna-os/bluefin-cli"},
            {"url": "https://example.com/releases", "regex": "v([\\d.]+)"},
            {"url": "https://example.com/api", "jsonpath": "$.version"},
            {"sourceforge": "project/path"},
            {"re": "v(.+)"},
            {},
        ):
            with self.subTest(checkver=checkver):
                self.assertEqual(self.errors(checkver), [])

    def test_rejects_http_empty_and_malformed_urls(self):
        for checkver in (
            {"github": "http://github.com/tuna-os/bluefin-cli"},
            {"github": ""},
            {"github": 5},
            {"github": None},
            {"github": "https://github.com/a b"},
            {"url": "http://example.com/releases"},
            {"url": ""},
            {"url": ["https://example.com/releases"]},
            {"url": 7},
            {"url": "example.com/releases"},
        ):
            with self.subTest(checkver=checkver):
                errors = self.errors(checkver)
                self.assertEqual(len(errors), 1, errors)
                self.assertIn("checkver", errors[0])

    def test_rejects_wrong_typed_checkver(self):
        for checkver in ([], ["https://e.com/x"], 3, None, True):
            with self.subTest(checkver=checkver):
                errors = self.errors(checkver)
                self.assertEqual(len(errors), 1, errors)
                self.assertIn("checkver must be a string or an object", errors[0])

    def test_rejects_upper_case_keys(self):
        for checkver in (
            {"URL": "http://e.com/x"},
            {"GitHub": "http://e.com/x"},
        ):
            with self.subTest(checkver=checkver):
                errors = self.errors(checkver)
                self.assertEqual(len(errors), 1, errors)
                self.assertIn("lower-case", errors[0])

    def test_generated_manifest_checkver_validates(self):
        from scripts.update_manifest import HOMEPAGE

        self.assertEqual(self.errors({"github": HOMEPAGE}), [])


class HomepageValidationTests(unittest.TestCase):
    def errors(self, **fields) -> list[str]:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tool.json"
            path.write_text(json.dumps(VALID | fields), encoding="utf-8")
            return [error.removeprefix(f"{path}: ") for error in validate_manifest(path)]

    def test_rejects_homepage_that_is_not_an_https_url(self):
        # Scoop's checkver fetches the homepage when checkver names no other source.
        for homepage in ("http://example.com", "not a url"):
            for fields in ({"checkver": "v([0-9.]+)"}, {"checkver": {"regex": "x"}}, {}):
                with self.subTest(homepage=homepage, **fields):
                    self.assertEqual(
                        self.errors(homepage=homepage, **fields),
                        ["homepage must be a valid https URL"],
                    )

    def test_accepts_an_https_homepage(self):
        self.assertEqual(self.errors(homepage="https://example.com", checkver="v([0-9.]+)"), [])

    def test_reports_a_missing_or_blank_homepage_once(self):
        for homepage in (None, "", " ", 5):
            with self.subTest(homepage=homepage):
                self.assertEqual(self.errors(homepage=homepage), ["missing non-empty homepage"])


class LicenseAndBlankFieldTests(unittest.TestCase):
    def errors(self, **overrides):
        manifest = VALID | overrides
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tool.json"
            path.write_text(json.dumps(manifest), encoding="utf-8")
            return validate_manifest(path)

    def test_accepts_a_string_license(self):
        self.assertEqual(self.errors(license="MIT"), [])

    def test_accepts_the_object_form_of_license(self):
        for license_value in (
            {"identifier": "MIT"},
            {"identifier": "MIT", "url": "https://example.com/l"},
            {"identifier": "Proprietary", "url": "https://example.com:8443/EULA"},
        ):
            with self.subTest(license=license_value):
                self.assertEqual(self.errors(license=license_value), [])

    def test_rejects_unusable_license_objects(self):
        for license_value in (
            {},
            {"identifier": ""},
            {"identifier": " "},
            {"identifier": None},
            {"identifier": 7},
            {"url": "https://example.com/l"},
            {"identifier": "MIT", "url": "http://x"},
            {"identifier": "MIT", "url": ""},
            {"identifier": "MIT", "url": None},
            {"identifier": "MIT", "url": ["https://example.com/l"]},
            {"Identifier": "MIT"},
            {"identifier": "MIT", "URL": "https://example.com/l"},
        ):
            with self.subTest(license=license_value):
                errors = self.errors(license=license_value)
                self.assertTrue(errors)
                self.assertTrue(all("license" in error for error in errors), errors)

    def test_license_object_errors_name_the_bad_part(self):
        errors = self.errors(license={"identifier": ""})
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("license.identifier must be a non-blank string", errors[0])
        errors = self.errors(license={"identifier": "MIT", "url": "http://x"})
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("license.url must be a valid https URL", errors[0])

    def test_wrong_typed_license_names_the_type_problem(self):
        for license_value, type_name in (
            (["MIT"], "list"),
            (7, "int"),
            (True, "bool"),
        ):
            with self.subTest(license=license_value):
                errors = self.errors(license=license_value)
                self.assertEqual(len(errors), 1, errors)
                self.assertIn("license must be a string or an object", errors[0])
                self.assertIn(type_name, errors[0])
                self.assertNotIn("missing", errors[0])

    def test_missing_or_null_license_is_reported_as_missing(self):
        manifest = {key: value for key, value in VALID.items() if key != "license"}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tool.json"
            path.write_text(json.dumps(manifest), encoding="utf-8")
            errors = validate_manifest(path)
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("missing non-empty license", errors[0])
        self.assertIn("missing non-empty license", self.errors(license=None)[0])

    def test_rejects_blank_description_homepage_and_license(self):
        for field in ("description", "homepage", "license"):
            for value in ("", " ", "\t\n"):
                with self.subTest(field=field, value=value):
                    errors = self.errors(**{field: value})
                    self.assertEqual(len(errors), 1, errors)
                    self.assertIn(f"missing non-empty {field}", errors[0])

    def test_generated_manifest_string_license_validates(self):
        release = {
            "tag_name": "v1.2.3",
            "assets": [
                {"name": name, "browser_download_url": f"https://example.com/{name}"}
                for name in ("bluefin-cli_1.2.3_windows_amd64.zip", "bluefin-cli_1.2.3_windows_arm64.zip")
            ],
        }
        checksums = parse_checksums(
            f"{'a' * 64}  bluefin-cli_1.2.3_windows_amd64.zip\n"
            f"{'b' * 64}  bluefin-cli_1.2.3_windows_arm64.zip\n"
        )
        manifest = build_manifest(release, checksums)
        self.assertIsInstance(manifest["license"], str)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bluefin-cli.json"
            path.write_text(json.dumps(manifest), encoding="utf-8")
            self.assertEqual(validate_manifest(path), [])


if __name__ == "__main__":
    unittest.main()
