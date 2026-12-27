"""GitHub et ses réponses sont simulés. Aucune clé de signature."""
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import reference
from test_catalog import fixture
from years import ASSET


class Reference(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        root = Path(work.name)
        self.dest = root / "incoming"
        source = root / "source"
        fixture(source)
        self.payload = {name: (source / name).read_bytes() for name in ("manifest.json", ASSET)}
        self.payload["manifest.sig"] = bytes(64)
        self.release = dict(tag_name="years-v1-20240101", draft=False, prerelease=False,
                            assets=[dict(name=name, state="uploaded", size=len(data))
                                    for name, data in self.payload.items()])
        self.requests = []
        self.network = Mock()
        self.network.open.side_effect = self.response
        for mocked in (patch("reference.remote_only"),
                       patch("reference.urllib.request.build_opener", return_value=self.network)):
            mocked.start()
            self.addCleanup(mocked.stop)

    def response(self, url, timeout):
        self.requests.append(url)
        body = (json.dumps(self.release).encode() if url == reference.LATEST
                else self.payload[url.rsplit("/", 1)[-1]])
        stream = io.BytesIO(body)
        stream.url = url
        stream.status = 200
        stream.headers = {}
        return stream

    def assert_clean(self):
        self.assertEqual([p.name for p in self.dest.parent.iterdir()], ["source"])

    def test_anonymous_pinned_and_verified_before_archive(self):
        base = f"https://github.com/{reference.REPO}/releases/download/years-v1-20240101/"
        # Aucune URL fournie par le JSON distant ne sert de destination.
        self.release["assets"][0]["browser_download_url"] = "https://example.invalid"
        def verify(command, **kwargs):
            self.assertEqual(command[2], "verify-manifest")
            self.assertEqual(self.requests, [reference.LATEST, base + "manifest.json", base + "manifest.sig"])
            self.assertFalse((Path(command[3]) / ASSET).exists())
        with patch.dict(os.environ, {"GITHUB_TOKEN": "unused"}), \
                patch("reference.subprocess.run", side_effect=verify) as auth:
            self.assertEqual(reference.download_reference(self.dest), self.dest)
        auth.assert_called_once()
        self.assertEqual(self.requests[-1], base + ASSET)
        self.assertEqual(len(self.requests), 4)
        self.assertEqual({p.name: p.read_bytes() for p in self.dest.iterdir()}, self.payload)

    def test_wrong_pinned_tag_fails_before_download(self):
        with patch.object(reference, "receive") as read:
            def metadata(opener, url, limit, output):
                self.assertTrue(url.endswith("/releases/tags/years-v1-20240301"))
                output.write(json.dumps(self.release).encode())
            read.side_effect = metadata
            with self.assertRaises(ValueError):
                reference.download_reference(self.dest, expected_tag="years-v1-20240301")
            read.assert_called_once()
            self.assert_clean()

    def test_invalid_signature_stops_before_archive(self):
        with self.assertRaises(subprocess.CalledProcessError):
            reference.download_reference(self.dest)
        self.assertEqual(len(self.requests), 3)
        self.assert_clean()

    def test_reject_bad_publication_before_assets(self):
        assets = self.release["assets"]
        for change in (dict(prerelease=True), dict(draft=True), dict(tag_name="../bad"),
                       dict(assets=assets[:-1]), dict(assets=assets + [assets[0]]),
                       dict(assets=[dict(assets[0], size=4097), *assets[1:]]),
                       dict(assets=[dict(assets[0], state="new"), *assets[1:]])):
            with self.subTest(change=change), patch.dict(self.release, change), self.assertRaises(ValueError):
                reference.download_reference(self.dest)
            self.assert_clean()
        self.assertEqual(set(self.requests), {reference.LATEST})

    def test_date_mismatch_stops_after_signature(self):
        self.release["tag_name"] = "years-v1-20240201"
        with patch("reference.subprocess.run"), self.assertRaises(ValueError):
            reference.download_reference(self.dest)
        self.assertEqual(len(self.requests), 3)
        self.assert_clean()

    def test_incomplete_oversized_and_altered_archive(self):
        body = self.payload[ASSET]
        for damaged in (body[:-1], body + b"x", bytes(len(body))):
            self.payload[ASSET] = damaged
            with patch("reference.subprocess.run"), self.assertRaises(ValueError):
                reference.download_reference(self.dest)
            self.assert_clean()

    def test_interrupt_does_not_expose_temporary_url(self):
        self.network.open.side_effect = TimeoutError("temporary URL")
        with self.assertRaises(ValueError) as error:
            reference.download_reference(self.dest)
        self.assertNotIn("temporary URL", str(error.exception))
        self.assert_clean()

    def test_limit_before_reading(self):
        response = self.response(reference.LATEST, timeout=30)
        response.headers = {"Content-Length": "9999999"}
        response.read = Mock(side_effect=AssertionError)
        self.network.open.side_effect = None
        self.network.open.return_value = response
        with self.assertRaises(ValueError):
            reference.download_reference(self.dest)
        response.read.assert_not_called()
        self.assert_clean()

    def test_existing_folder_untouched(self):
        self.dest.mkdir()
        (self.dest / "keep").touch()
        with self.assertRaises(ValueError):
            reference.download_reference(self.dest)
        self.assertTrue((self.dest / "keep").exists())
        self.network.open.assert_not_called()

    def test_redirect_rejected(self):
        for url in ("http://github.com", "https://github.com.example.invalid", "https://x@github.com"):
            with self.assertRaises(ValueError):
                reference.GitHubRedirects().redirect_request(None, None, 302, "", {}, url)
