import gzip
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree.ElementTree import ParseError

import years
from years import ASSET, build, describe
from simulate import Simulation, compare, read_checked

SAMPLE = '<master id="2"><title>Non diffusé</title><year>1973</year></master>'


def synthetic_source(source, date, content):
    archive = source / f"discogs_{date}_masters.xml.gz"
    xml = f"<masters>{content}</masters>"
    archive.write_bytes(gzip.compress(xml.encode(), mtime=0))
    digest = describe(archive.read_bytes())["sha256"]
    (source / f"discogs_{date}_CHECKSUM.txt").write_text(f"{digest}  {archive.name}\n")


def synthetic_months(folder):
    folder.mkdir()
    # Une année corrigée, une année récupérée et un identifiant supprimé.
    common = "".join(f'<master id="{i}"><year>{1950 + i % 70}</year></master>'
                     for i in range(1, 2001))
    first = common + '<master id="2001"><year>1979</year></master><master id="2002"/><master id="2003"/>'
    second = common + '<master id="2001"><year>1980</year></master><master id="2002"><year>1967</year></master><master id="2004"/>'
    synthetic_source(folder, "20261101", first)
    synthetic_source(folder, "20261201", second)


def fixture(dest, month=1, content=SAMPLE):
    date = f"2024{month:02}01"
    with tempfile.TemporaryDirectory() as work:
        source = Path(work)
        synthetic_source(source, date, content)
        return build(date, dest, source)


class CatalogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.first = self.root / "one"
        self.second = self.root / "two"
        releases = self.root / "releases"
        releases.mkdir()
        self.session = Simulation(releases)

    def test_two_synthetic_months(self):
        source = self.root / "source"
        synthetic_months(source)
        build("20261101", self.first, source)
        build("20261201", self.second, source)
        report = compare(self.first, self.second)
        self.assertEqual(report["alerts"], [])
        self.assertEqual(report["changes"], dict(added=1, removed=1, gained=1,
                                                lost=0, corrected=1, decades=1))

    def test_exact_key_unknown_holes_and_privacy(self):
        data = SAMPLE + '<master id="1"/><master id="4"><year>2025</year></master>' \
            '<master id="5"><year>0</year></master><master id="6"><year>1800</year></master>' \
            '<master id="7"><extra><year>1979</year></extra></master>'
        with patch.object(years, "BLOCK", 7):
            fixture(self.first, content=data)
        stats, codes = read_checked(self.first)
        self.assertEqual(codes, bytes([0, 1, 175, 0, 1, 1, 2, 1]))
        self.assertEqual((stats["known"], stats["unknown"], stats["future"]), (2, 3, 1))
        self.assertNotIn("Non diffus", str(stats))

    def test_reproducible(self):
        fixture(self.first)
        fixture(self.second)
        for name in (ASSET, "manifest.json"):
            self.assertEqual((self.first/name).read_bytes(), (self.second/name).read_bytes())

    def test_bad_xml_or_ids(self):
        for xml in ["", SAMPLE * 2, '<wrong/>', '<master id="0"/>',
                    '<master id="2"><year>abc</year></master>', '<master id="1000000000"/>',
                    '<master id="9"><year>2001</year><year>2000</year></master>', '<master>']:
            with self.subTest(xml=xml), self.assertRaises((ValueError, ParseError)):
                fixture(self.first, content=xml)
            self.assertFalse(self.first.exists())

    def test_bad_checksum_missing_ambiguous_html(self):
        p = self.root / "checksum"
        for text in ["<html>", "0"*64+" other.gz", ("0"*64+" archive.gz\n")*2]:
            p.write_text(text)
            with self.assertRaises(ValueError):
                years.checksum(p, "archive.gz")

    def test_invalid_or_truncated_source(self):
        archive = self.root / "data"
        for data in [b"invalid", gzip.compress(b"<masters/>")[:-2],
                     gzip.compress(b"<!DOCTYPE masters><masters/>")]:
            archive.write_bytes(data)
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                years.extract(archive, "0"*64, 2024)
            with self.assertRaises((ValueError, OSError, EOFError)):
                years.extract(archive, describe(data)["sha256"], 2024)

    def test_interrupted_download_cleanup(self):
        paths = []

        def interrupt(name, directory, _):
            paths.append(directory)
            (directory/name).write_bytes(b"partial")
            raise KeyboardInterrupt

        with patch.object(years, "download", interrupt), self.assertRaises(KeyboardInterrupt):
            build("20240101", self.first)
        self.assertFalse(paths[0].exists())
        self.assertFalse(self.first.exists())

    def test_manifest_and_archive_corruption(self):
        stats = fixture(self.first)
        manifest = self.first / "manifest.json"
        for field, value in [("format", 2), ("asset", "../other"), ("known", 0)]:
            manifest.write_text(json.dumps({**stats, field: value}))
            with self.assertRaises(ValueError):
                read_checked(self.first)
        manifest.write_text(json.dumps(stats))
        path = self.first / ASSET
        path.write_bytes(path.read_bytes()[:-1])
        with self.assertRaises(ValueError):
            read_checked(self.first)

    def test_limit(self):
        with patch.object(years, "MAX_XML", 3), self.assertRaises(ValueError):
            fixture(self.first)

    def test_unchanged_payload_and_wrong_month(self):
        fixture(self.first)
        fixture(self.second, 2)
        self.assertTrue(compare(self.first, self.second)["unchanged"])
        with self.assertRaises(ValueError):
            compare(self.second, self.first)

    def test_shift_is_flagged_and_previous_survives(self):
        fixture(self.first)
        fixture(self.second, 2, SAMPLE.replace("1973", "1984"))
        report = compare(self.first, self.second)
        self.assertEqual(report["changes"]["decades"], 1)
        self.session.install(self.first)
        with self.assertRaisesRegex(ValueError, "humaine"):
            self.session.install(self.second)
        self.assertEqual(list(self.session.valid), ["20240101"])

    def test_rotation_failure_protection_and_retry(self):
        session = self.session
        for month in range(1, 7):
            path = self.root / str(month)
            fixture(path, month)
            if month == 2:
                session.protected.add("20240101")
            if month == 5:
                def broken(src, dest):
                    shutil.copytree(src, dest)
                    (dest/ASSET).write_bytes(b"partial")
                before = set(session.root.iterdir())
                with self.assertRaises(ValueError):
                    session.install(path, broken)
                self.assertEqual(before, set(session.root.iterdir()))
            session.install(path)
            session.install(path)
        session.clean()
        self.assertEqual(sorted(session.valid), ["20240101","20240401","20240501","20240601"])
        session.protected.clear()
        session.clean()
        session.clean()
        self.assertEqual(sorted(p.name for p in session.root.iterdir()),
                         ["20240401","20240501","20240601"])

    def test_malformed_source_never_replaces(self):
        fixture(self.first)
        self.session.install(self.first)
        with self.assertRaises(FileNotFoundError):
            build("20240201", self.second, self.root)
        with self.assertRaises(ValueError):
            build("../wrong", self.second)
        self.assertEqual(list(self.session.valid), ["20240101"])
        self.assertFalse(self.second.exists())

    def test_rollback_and_unrelated_paths(self):
        sentinel = self.session.root / "other"
        sentinel.mkdir()
        fixture(self.first)
        fixture(self.second, 2)
        self.session.install(self.second)
        with self.assertRaises(ValueError):
            self.session.install(self.first)
        self.session.clean()
        self.assertTrue(sentinel.exists())
        self.assertEqual(list(self.session.valid), ["20240201"])

    def test_corrupt_retained_release_suspends_cleanup(self):
        for month in range(1, 5):
            path = self.root / str(month)
            fixture(path, month)
            if month == 2:
                self.session.protected.add("20240101")
            self.session.install(path)
        self.session.protected.clear()
        (self.session.root / "20240301" / ASSET).write_bytes(b"partial")
        with self.assertRaises(ValueError):
            self.session.clean()
        self.assertTrue((self.session.root / "20240101").is_dir())

    def test_signature_fails_closed(self):
        fixture(self.first)
        script = Path(__file__).with_name("signature.mjs")
        def invoke(mode):
            return subprocess.run(["node", str(script), mode, str(self.first)],
                                  capture_output=True, env={"PATH": os.environ["PATH"]})
        self.assertEqual(invoke("check-payload").returncode, 0)
        self.assertNotEqual(invoke("sign").returncode, 0)
        self.assertNotEqual(invoke("verify").returncode, 0)
        (self.first / "manifest.sig").write_bytes(bytes(64))
        self.assertNotEqual(invoke("verify").returncode, 0)
        (self.first / ASSET).write_bytes(b"modified")
        self.assertNotEqual(invoke("check-payload").returncode, 0)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--months":
        synthetic_months(Path(sys.argv[2]))
    elif len(sys.argv) == 3 and sys.argv[1] == "--fixture":
        fixture(Path(sys.argv[2]))
    else:
        unittest.main()
