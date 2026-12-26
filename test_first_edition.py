"""Préparation et relecture simulées sur données synthétiques."""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import first_edition as first
from test_catalog import fixture


class FirstEdition(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.folder = self.root / "sample"
        self.info = fixture(self.folder)
        self.info["origin"] = first.ORIGIN
        self.save()
        for name, value in dict(BASE_DATE=self.info["date"], BASE_INDEX=self.info["index"]["sha256"],
                                SOURCE=self.info["sourceSHA256"],
                                COUNTS={k: self.info[k] for k in first.COUNTS}).items():
            mock = patch.object(first, name, value)
            mock.start()
            self.addCleanup(mock.stop)

    def save(self):
        (self.folder / first.MANIFEST).write_text(json.dumps(self.info))

    def test_only_exact_candidate(self):
        self.assertEqual(first.check_first(self.folder), self.info)
        for key, value in (("unexpected", True), ("date", "20240301"),
                           ("sourceSHA256", "0"*64), ("origin", dict(first.ORIGIN, license="other"))):
            with self.subTest(key=key):
                original = self.info.copy()
                self.info[key] = value
                self.save()
                with self.assertRaises(ValueError):
                    first.check_first(self.folder)
                self.info = original

    def test_wrong_index_even_with_matching_internal_checksums(self):
        with patch.object(first, "BASE_INDEX", "0"*64), self.assertRaises(ValueError):
            first.check_first(self.folder)

    def test_wrong_signature(self):
        (self.folder / first.SIGNATURE).write_bytes(bytes(64))
        with self.assertRaises(subprocess.CalledProcessError):
            first.check_first(self.folder, signed=True)

    def test_complete_preparation_and_no_overwrite(self):
        def generate(session, date):
            shutil.copytree(self.folder, session.root / date)
            return {"status": "installed"}
        destination = self.root / "stage"
        with patch.object(first, "remote_only"), patch.object(first, "run", side_effect=generate) as build:
            self.assertEqual(first.prepare(destination), self.info)
            with self.assertRaises(ValueError):
                first.prepare(destination)
            build.assert_called_once()
        self.assertEqual(first.check_first(destination), self.info)
        self.assertEqual(set(self.root.iterdir()), {self.folder, destination})

    def test_failed_preparation_leaves_nothing(self):
        with patch.object(first, "remote_only"), patch.object(first, "run", return_value={"status":"retained"}):
            with self.assertRaises(ValueError):
                first.prepare(self.root / "stage")
            self.assertEqual(list(self.root.iterdir()), [self.folder])

    def test_publishable_files_only(self):
        (self.folder / "table.parquet").touch()
        with self.assertRaises(ValueError):
            first.check_first(self.folder)

    def test_public_readback_and_rejection(self):
        (self.folder / first.SIGNATURE).write_bytes(bytes(64))
        def receive(dest):
            return shutil.copytree(self.folder, dest)
        with patch.object(first, "remote_only"), patch("first_edition.subprocess.run"), \
                patch("reference.download_reference", side_effect=receive) as download:
            first.compare_public(self.folder)
            def different(dest):
                receive(dest)
                (dest / first.SIGNATURE).write_bytes(b"x" * 64)
                return dest
            download.side_effect = different
            with self.assertRaises(ValueError):
                first.compare_public(self.folder)
