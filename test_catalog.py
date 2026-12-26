import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import years
from years import ASSET, YearIndex, describe, write_candidate
from simulate import Simulation, compare, read_checked

SAMPLE = ((2, "1973"),)


def fixture(dest, month=1, content=SAMPLE):
    date = f"2024{month:02}01"
    index = YearIndex(2024)
    for key, value in content:
        index.add(key, value)
    digest = describe(json.dumps(content).encode())["sha256"]
    return write_candidate(date, dest, digest, *index.close())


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
        common = tuple((i, str(1950 + i % 70)) for i in range(1, 2001))
        fixture(self.first, 1, common + ((2001, "1979"), (2002, ""), (2003, "")))
        fixture(self.second, 2, common + ((2001, "1980"), (2002, "1967"), (2004, "")))
        report = compare(self.first, self.second)
        self.assertEqual(report["alerts"], [])
        self.assertEqual(report["changes"], dict(added=1, removed=1, gained=1,
                                                lost=0, corrected=1, decades=1))

    def test_exact_key_unknown_holes_and_privacy(self):
        data = SAMPLE + ((1, ""), (4, "2025"), (5, "0"), (6, "1800"), (7, ""))
        fixture(self.first, content=data)
        stats, codes = read_checked(self.first)
        self.assertEqual(codes, bytes([0, 1, 175, 0, 1, 1, 2, 1]))
        self.assertEqual((stats["known"], stats["unknown"], stats["future"]), (2, 3, 1))
        self.assertEqual(set(stats), {"format", "date", "asset", "sourceSHA256", "compressed",
                                     "index", "known", "unknown", "future", "masters"})

    def test_reproducible(self):
        fixture(self.first)
        fixture(self.second)
        for name in (ASSET, "manifest.json"):
            self.assertEqual((self.first/name).read_bytes(), (self.second/name).read_bytes())

    def test_invalid_rows(self):
        for rows in [(), SAMPLE * 2, ((0, "2000"),), ((2, "abc"),), ((1, "19999"),),
                     ((years.MAX_INDEX, "2000"),), ((True, "2000"),), ((2, ""),)]:
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                fixture(self.first, content=rows)
            self.assertFalse(self.first.exists())

    def test_ambiguous_or_malformed_manifest(self):
        fixture(self.first)
        path = self.first / "manifest.json"
        data = path.read_text()
        for bad in ['{"format":1,' + data[1:], '[]', '{}', ' ' * 4097,
                    data.replace('"format":1', '"format":true'),
                    data.replace('"bytes":', '"bytes":0,"bytes":')]:
            path.write_text(bad)
            with self.assertRaises(ValueError):
                read_checked(self.first)

    def test_invalid_candidate_metadata(self):
        index = YearIndex(2024)
        index.add(1, "2000")
        for date, digest in [("../wrong", "0"*64), ("20240231", "0"*64), ("20240201", "")]:
            with self.assertRaises(ValueError):
                write_candidate(date, self.first, digest, *index.close())
            self.assertFalse(self.first.exists())

    def test_duplicate_does_not_change_counters(self):
        index = YearIndex(2024)
        index.add(1, "2000")
        original = index.close()
        with self.assertRaises(ValueError):
            index.add(1, "")
        self.assertEqual(index.close(), original)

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
        with patch.object(years, "MAX_INDEX", 2), self.assertRaises(ValueError):
            fixture(self.first)

    def test_unchanged_payload_and_wrong_month(self):
        fixture(self.first)
        fixture(self.second, 2)
        self.assertTrue(compare(self.first, self.second)["unchanged"])
        with self.assertRaises(ValueError):
            compare(self.second, self.first)

    def test_shift_is_flagged_and_previous_survives(self):
        fixture(self.first)
        fixture(self.second, 2, ((2, "1984"),))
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

    def test_malformed_manifest_never_replaces(self):
        fixture(self.first)
        self.session.install(self.first)
        fixture(self.second, 2)
        (self.second / "manifest.json").write_text("{}")
        with self.assertRaises(ValueError):
            self.session.install(self.second)
        self.assertEqual(list(self.session.valid), ["20240101"])
        self.assertFalse((self.session.root / "20240201").exists())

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
    if len(sys.argv) == 3 and sys.argv[1] == "--fixture":
        fixture(Path(sys.argv[2]))
    else:
        unittest.main()
