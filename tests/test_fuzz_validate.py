"""Seeded randomized checks: the validators never raise on untrusted input."""

import json
import random
import tempfile
import unittest
from pathlib import Path

from scripts.update_manifest import parse_checksums
from scripts.validate_manifests import validate_manifest

SEED = 20240601
CASES = 2500
KEYS = [
    "version", "description", "homepage", "license", "url", "hash", "bin",
    "architecture", "shortcuts", "installer", "Architecture", "URL", "HASH",
    "bín", "ǀurl", "64bit", "32bit", "arm64", "", "İ", "ſ",
]
STRINGS = [
    "", "1.2.3", "nightly", "NIGHTLY", "https://example.com/a.zip", "http://x",
    "sha256:" + "a" * 64, "sha512:" + "b" * 128, "md5:" + "c" * 32, "a" * 64,
    ":", "::", "é", "\u0000", "\ud800", "ſha256:" + "a" * 64, "tool.exe",
]


def rand_json(rng: random.Random, depth: int = 0):
    kind = rng.randrange(9 if depth < 4 else 6)
    if kind == 0:
        return None
    if kind == 1:
        return rng.choice([True, False])
    if kind == 2:
        return rng.choice([0, -1, 7, 2**70, 1.5, 1e308])
    if kind in (3, 4, 5):
        return rng.choice(STRINGS)
    if kind in (6, 7):
        return [rand_json(rng, depth + 1) for _ in range(rng.randrange(4))]
    return {
        rng.choice(KEYS): rand_json(rng, depth + 1) for _ in range(rng.randrange(5))
    }


def rand_manifest(rng: random.Random):
    if rng.random() < 0.1:
        return rand_json(rng)
    manifest = {key: rand_json(rng) for key in KEYS if rng.random() < 0.4}
    if rng.random() < 0.5:
        manifest["architecture"] = {
            rng.choice(KEYS): rand_json(rng) for _ in range(rng.randrange(4))
        }
    return manifest


def rand_text(rng: random.Random) -> str:
    alphabet = ["a", "F", "0", " ", "\t", "*", "\n", "\r", "é", "\x00", "-", "."]
    lines = []
    for _ in range(rng.randrange(6)):
        if rng.random() < 0.5:
            lines.append(f"{rng.choice(STRINGS)} {rng.choice(['*', ''])}{rng.choice(STRINGS)}")
        else:
            lines.append("".join(rng.choice(alphabet) for _ in range(rng.randrange(20))))
    return rng.choice(["\n", "\r\n", "\x0b", " "]).join(lines)


class FuzzTests(unittest.TestCase):
    def test_validate_manifest_never_raises(self):
        rng = random.Random(SEED)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.json"
            for case in range(CASES):
                doc = rand_manifest(rng)
                path.write_text(json.dumps(doc), encoding="utf-8")
                errors = validate_manifest(path)
                self.assertIsInstance(errors, list, doc)
                self.assertTrue(all(isinstance(e, str) for e in errors), doc)

    def test_validate_manifest_survives_bad_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.json"
            samples = [
                b"\xff\xfe\x00bad",
                b"",
                b"[" * 100000,
                b'{"a":' * 100000,
                b"\xef\xbb\xbf{}",
            ]
            for raw in samples:
                path.write_bytes(raw)
                errors = validate_manifest(path)
                self.assertTrue(errors)
                self.assertTrue(all(isinstance(e, str) for e in errors))
            self.assertIsInstance(validate_manifest(Path(tmp) / "missing.json"), list)

    def test_parse_checksums_never_raises(self):
        rng = random.Random(SEED + 1)
        for _ in range(CASES):
            text = rand_text(rng)
            result = parse_checksums(text)
            self.assertIsInstance(result, dict, text)
            for key, value in result.items():
                self.assertIsInstance(key, str)
                self.assertIsInstance(value, str)


if __name__ == "__main__":
    unittest.main()
