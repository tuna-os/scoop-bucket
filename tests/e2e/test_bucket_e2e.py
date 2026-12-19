"""End-to-end CLI tests for Scoop bucket manifest generation and validation."""

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[2]
UPDATE_SCRIPT = REPO_ROOT / "scripts" / "update_manifest.py"
VALIDATE_SCRIPT = REPO_ROOT / "scripts" / "validate_manifests.py"

PRODUCER_BASE = "https://github.com/tuna-os/bluefin-cli/releases/download"

SITECUSTOMIZE_SOURCE = """\
import http.client
import os
import urllib.request
from urllib.parse import urlsplit

_BASE = os.environ.get("SCOOP_E2E_HTTP_BASE")
if _BASE:

    class _LocalHTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req):
            parts = urlsplit(req.full_url)
            target = f"{_BASE}/{parts.netloc}{parts.path}"
            if parts.query:
                target = f"{target}?{parts.query}"
            redirected = urllib.request.Request(
                target,
                data=req.data,
                headers=dict(req.header_items()),
                method=req.get_method(),
            )
            redirected.timeout = req.timeout
            return self.do_open(http.client.HTTPConnection, redirected)

    urllib.request.install_opener(urllib.request.build_opener(_LocalHTTPSHandler))
"""


def _make_release(version: str, published_at: datetime) -> dict:
    tag = f"v{version}"
    names = [
        f"bluefin-cli_{version}_windows_amd64.zip",
        f"bluefin-cli_{version}_windows_arm64.zip",
        "checksums.txt",
    ]
    return {
        "tag_name": tag,
        "published_at": published_at.isoformat().replace("+00:00", "Z"),
        "assets": [
            {"name": name, "browser_download_url": f"{PRODUCER_BASE}/{tag}/{name}"}
            for name in names
        ],
    }


def _make_checksums(version: str, amd64_hex: str = "a" * 64, arm64_hex: str = "b" * 64) -> str:
    return (
        f"{amd64_hex}  bluefin-cli_{version}_windows_amd64.zip\n"
        f"{arm64_hex}  bluefin-cli_{version}_windows_arm64.zip\n"
    )


class _StubGitHubServer:
    """Local HTTP server emulating GitHub releases API and release assets."""

    def __init__(self) -> None:
        self.routes: dict[str, tuple[int, str, bytes]] = {}
        self.requests: list[tuple[str, dict[str, str]]] = []
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                path = urlsplit(self.path).path
                parent.requests.append((path, {k.lower(): v for k, v in self.headers.items()}))
                entry = parent.routes.get(path)
                if entry is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                status, content_type, body = entry
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def set_json(self, path: str, payload: object) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.routes[path] = (200, "application/json", body)

    def set_bytes(self, path: str, body: bytes) -> None:
        self.routes[path] = (200, "application/octet-stream", body)

    def __enter__(self) -> "_StubGitHubServer":
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


class BucketEndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self._temp_dir.name)
        self.site_dir = self.root / "site"
        self.site_dir.mkdir()
        (self.site_dir / "sitecustomize.py").write_text(SITECUSTOMIZE_SOURCE, encoding="utf-8")

    def tearDown(self) -> None:
        self._temp_dir.cleanup()

    def _run_cli(
        self,
        script: Path,
        *args: str,
        cwd: Path | None = None,
        http_base: str | None = None,
        github_token: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.pop("GITHUB_TOKEN", None)
        if github_token is not None:
            env["GITHUB_TOKEN"] = github_token
        if http_base is not None:
            env["SCOOP_E2E_HTTP_BASE"] = http_base
            existing = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = (
                f"{self.site_dir}{os.pathsep}{existing}" if existing else str(self.site_dir)
            )
        return subprocess.run(
            [sys.executable, str(script), *args],
            cwd=cwd or REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_publish_validate_and_freshness_workflow(self) -> None:
        now = datetime.now(timezone.utc)
        release = _make_release("1.2.3", now - timedelta(hours=1))
        checksums = _make_checksums("1.2.3")

        with _StubGitHubServer() as server:
            server.set_json("/api.github.com/repos/tuna-os/bluefin-cli/releases/latest", release)
            server.set_json("/api.github.com/repos/tuna-os/bluefin-cli/releases", [release])
            server.set_bytes(
                "/github.com/tuna-os/bluefin-cli/releases/download/v1.2.3/checksums.txt",
                checksums.encode("utf-8"),
            )

            bucket_dir = self.root / "bucket"
            manifest_path = bucket_dir / "bluefin-cli.json"

            publish = self._run_cli(
                UPDATE_SCRIPT,
                "--output",
                str(manifest_path),
                http_base=server.base_url,
                github_token="e2e-secret-token",
            )
            self.assertEqual(publish.returncode, 0, publish.stderr)
            self.assertIn("for bluefin-cli 1.2.3", publish.stdout)
            self.assertTrue(manifest_path.is_file())

            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["version"], "1.2.3")
            self.assertEqual(manifest["bin"], "bluefin-cli.exe")
            self.assertEqual(manifest["architecture"]["64bit"]["hash"], "a" * 64)
            self.assertEqual(manifest["architecture"]["arm64"]["hash"], "b" * 64)

            api_headers = [
                headers
                for path, headers in server.requests
                if path.startswith("/api.github.com/")
            ]
            asset_headers = [
                headers for path, headers in server.requests if path.startswith("/github.com/")
            ]
            self.assertTrue(api_headers)
            self.assertTrue(asset_headers)
            self.assertEqual(api_headers[0].get("authorization"), "Bearer e2e-secret-token")
            self.assertNotIn("authorization", asset_headers[0])

            validate = self._run_cli(
                VALIDATE_SCRIPT,
                "--bucket",
                str(bucket_dir),
                "--forbid-empty",
            )
            self.assertEqual(validate.returncode, 0, validate.stderr)
            self.assertIn("Validated 1 manifest(s).", validate.stdout)

            fresh = self._run_cli(
                UPDATE_SCRIPT,
                "--output",
                str(manifest_path),
                "--check-freshness",
                http_base=server.base_url,
            )
            self.assertEqual(fresh.returncode, 0, fresh.stderr)
            self.assertIn("is current with tuna-os/bluefin-cli v1.2.3", fresh.stdout)

    def test_freshness_check_detects_content_drift_and_release_lag(self) -> None:
        now = datetime.now(timezone.utc)
        current = _make_release("1.2.3", now - timedelta(hours=2))
        checksums = _make_checksums("1.2.3")

        with _StubGitHubServer() as server:
            server.set_json("/api.github.com/repos/tuna-os/bluefin-cli/releases/latest", current)
            server.set_json("/api.github.com/repos/tuna-os/bluefin-cli/releases", [current])
            server.set_bytes(
                "/github.com/tuna-os/bluefin-cli/releases/download/v1.2.3/checksums.txt",
                checksums.encode("utf-8"),
            )

            bucket_dir = self.root / "bucket"
            manifest_path = bucket_dir / "bluefin-cli.json"
            publish = self._run_cli(
                UPDATE_SCRIPT, "--output", str(manifest_path), http_base=server.base_url
            )
            self.assertEqual(publish.returncode, 0, publish.stderr)

            # Tamper with a hash while keeping the manifest schema-valid.
            tampered = json.loads(manifest_path.read_text(encoding="utf-8"))
            tampered["architecture"]["64bit"]["hash"] = "f" * 64
            manifest_path.write_text(
                json.dumps(tampered, indent=4, ensure_ascii=False) + "\n", encoding="utf-8"
            )
            validate_tampered = self._run_cli(
                VALIDATE_SCRIPT, "--bucket", str(bucket_dir), "--forbid-empty"
            )
            self.assertEqual(validate_tampered.returncode, 0, validate_tampered.stderr)

            drift = self._run_cli(
                UPDATE_SCRIPT,
                "--output",
                str(manifest_path),
                "--check-freshness",
                http_base=server.base_url,
            )
            self.assertEqual(drift.returncode, 1)
            self.assertIn("differs in: architecture", drift.stderr)

            # Restore clean 1.2.3 manifest, then publish a 48h-old 1.2.4 release upstream.
            restore = self._run_cli(
                UPDATE_SCRIPT, "--output", str(manifest_path), http_base=server.base_url
            )
            self.assertEqual(restore.returncode, 0, restore.stderr)

            newer = _make_release("1.2.4", now - timedelta(hours=48))
            server.set_json(
                "/api.github.com/repos/tuna-os/bluefin-cli/releases", [newer, current]
            )

            stale = self._run_cli(
                UPDATE_SCRIPT,
                "--output",
                str(manifest_path),
                "--check-freshness",
                http_base=server.base_url,
            )
            self.assertEqual(stale.returncode, 1)
            self.assertIn("1 release(s) unpublished", stale.stderr)

            within_window = self._run_cli(
                UPDATE_SCRIPT,
                "--output",
                str(manifest_path),
                "--check-freshness",
                "--max-lag-hours",
                "72",
                http_base=server.base_url,
            )
            self.assertEqual(within_window.returncode, 0, within_window.stderr)
            self.assertIn("behind tuna-os/bluefin-cli by 1 release(s)", within_window.stdout)

    def test_publish_fails_without_writing_when_checksum_is_missing(self) -> None:
        now = datetime.now(timezone.utc)
        release = _make_release("1.2.3", now)
        incomplete_checksums = f"{'a' * 64}  bluefin-cli_1.2.3_windows_amd64.zip\n"

        with _StubGitHubServer() as server:
            server.set_json("/api.github.com/repos/tuna-os/bluefin-cli/releases/latest", release)
            server.set_bytes(
                "/github.com/tuna-os/bluefin-cli/releases/download/v1.2.3/checksums.txt",
                incomplete_checksums.encode("utf-8"),
            )

            manifest_path = self.root / "bucket" / "bluefin-cli.json"
            result = self._run_cli(
                UPDATE_SCRIPT, "--output", str(manifest_path), http_base=server.base_url
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("bluefin-cli_1.2.3_windows_arm64.zip", result.stderr)
            self.assertFalse(manifest_path.exists())

    def test_validate_cli_exit_codes_and_repo_root_resolution(self) -> None:
        empty_bucket = self.root / "empty-bucket"
        empty_bucket.mkdir()

        bootstrap = self._run_cli(VALIDATE_SCRIPT, "--bucket", str(empty_bucket))
        self.assertEqual(bootstrap.returncode, 0, bootstrap.stderr)
        self.assertIn("No manifests published yet", bootstrap.stdout)

        strict = self._run_cli(VALIDATE_SCRIPT, "--bucket", str(empty_bucket), "--forbid-empty")
        self.assertEqual(strict.returncode, 1)
        self.assertIn("no manifests found", strict.stderr)

        missing = self._run_cli(VALIDATE_SCRIPT, "--bucket", str(self.root / "does-not-exist"))
        self.assertEqual(missing.returncode, 1)
        self.assertIn("bucket directory not found", missing.stderr)

        bad_bucket = self.root / "bad-bucket"
        nested = bad_bucket / "nested"
        nested.mkdir(parents=True)
        (nested / "bad.JSON").write_text(
            json.dumps(
                {
                    "version": "nightly",
                    "description": "Broken",
                    "homepage": "https://example.com",
                    "license": "Apache-2.0",
                    "url": "http://example.com/tool.zip",
                    "hash": "md5:" + "a" * 32,
                    "bin": "tool.exe",
                    "URL": "https://example.com/ignored.zip",
                }
            ),
            encoding="utf-8",
        )
        invalid = self._run_cli(VALIDATE_SCRIPT, "--bucket", str(bad_bucket), "--forbid-empty")
        self.assertEqual(invalid.returncode, 1)
        self.assertIn("skip the hash check", invalid.stderr)
        self.assertIn("valid https URL", invalid.stderr)
        self.assertIn("is not accepted", invalid.stderr)
        self.assertIn("must be lower-case ASCII", invalid.stderr)

        # Running from a different working directory still resolves repo_root / bucket.
        from_temp_cwd = self._run_cli(VALIDATE_SCRIPT, cwd=self.root)
        self.assertEqual(from_temp_cwd.returncode, 0, from_temp_cwd.stderr)


if __name__ == "__main__":
    unittest.main()
