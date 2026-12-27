import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import stable


class SyncTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.rows = [
            dict(id=k, version="1.2.3", publishedAt="2026-01-01",
                 sha256=hashlib.sha256(k.encode()).hexdigest(),
                 url=f"{stable.ROOT}/{folder}/Peakron-1.2.3-{suffix}")
            for k, (folder, suffix) in stable.PLATFORMS.items()
        ]
        self.latest = dict(id=10, tag_name="v1.2.2", assets=[])
        self.draft = None
        self.uploads = []
        self.feed = b"version: 1.2.3\npath: Peakron-1.2.3-x64.exe\nreleaseNotes: Fixed playback.\n"
        self.broken = False
        for name in ("fetch", "api", "gh"):
            mock = patch.object(stable, name, getattr(self, name))
            mock.start()
            self.addCleanup(mock.stop)

    def fetch(self, url, path=None):
        if url.endswith("/releases.json"):
            return json.dumps({"schema": 1, "releases": self.rows})
        if url.endswith("/latest.yml"):
            return self.feed
        row = next(row for row in self.rows if row["url"] == url)
        path.write_bytes(b"broken" if self.broken else row["id"].encode())

    def api(self, path, *args):
        if path == "releases/latest":
            return self.latest
        if path == "releases?per_page=100":
            return [self.draft] if self.draft else []
        if path == "releases":
            body = next(x[5:] for x in args if x.startswith("body="))
            self.draft = dict(id=12, assets=[], draft=True, tag_name="v1.2.3",
                              author={"login": "github-actions[bot]"}, body=body,
                              prerelease=False, html_url="test")
            return self.draft
        self.assertEqual(path, "releases/12")
        if args:
            self.assertIn("draft=false", args)
            self.assertEqual(len(self.draft["assets"]), 4)
            self.draft["draft"] = False
            self.latest = self.draft
        return self.draft

    def gh(self, command, action, tag, filename, *args):
        self.assertEqual((command, action, tag), ("release", "upload", "v1.2.3"))
        path = Path(filename)
        self.uploads.append(path.name)
        self.draft["assets"].append(dict(name=path.name, state="uploaded",
            digest="sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()))

    def test_publish_then_repeat(self):
        stable.sync(self.folder, True)
        self.assertIn("Fixed playback.", self.latest["body"])
        self.assertIn("[Download Peakron](https://peakron.net/downloads)", self.latest["body"])
        self.assertNotIn("utm_", self.latest["body"])
        self.assertIn(stable.CHECKSUMS, self.uploads)
        stable.sync(self.folder, True)
        self.assertEqual(len(self.uploads), 4)

    def test_resume_partial_draft(self):
        with patch.object(stable, "gh", side_effect=[None, RuntimeError("interrupted")]):
            with self.assertRaises(RuntimeError):
                stable.sync(self.folder, True)
        self.assertTrue(self.draft["draft"])
        self.gh("release", "upload", "v1.2.3", self.folder / stable.CHECKSUMS)
        stable.sync(self.folder, True)
        self.assertEqual(len(self.uploads), 4)

    def test_no_write_in_verify_mode(self):
        stable.sync(self.folder, False)
        self.assertIsNone(self.draft)

    def test_incomplete_or_untrusted_catalog(self):
        for change in (dict(version="2.0.0"), dict(url="https://example.org/other"),
                       dict(id="linux-x64"), dict(sha256="bad")):
            with self.subTest(change=change), patch.dict(self.rows[0], change):
                with self.assertRaises(ValueError):
                    stable.sync(self.folder, True)
        self.rows.pop()
        with self.assertRaises(ValueError):
            stable.sync(self.folder, True)
        self.assertIsNone(self.draft)

    def test_feed_mismatch(self):
        self.feed = b"version: 1.2.2"
        with self.assertRaises(ValueError):
            stable.sync(self.folder, True)
        self.assertIsNone(self.draft)

    def test_bad_package(self):
        self.broken = True
        with self.assertRaisesRegex(ValueError, "Checksum"):
            stable.sync(self.folder, True)
        self.assertIsNone(self.draft)

    def test_no_rollback(self):
        self.latest["tag_name"] = "v1.2.10"
        with self.assertRaisesRegex(ValueError, "older"):
            stable.sync(self.folder, True)

    def test_never_replace_assets(self):
        stable.sync(self.folder, True)
        self.latest["assets"][0]["digest"] = "sha256:bad"
        with self.assertRaisesRegex(ValueError, "Conflicting"):
            stable.sync(self.folder, True)
        self.assertEqual(len(self.uploads), 4)
