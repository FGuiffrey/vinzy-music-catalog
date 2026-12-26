"""Simulation du brouillon et de la publication, sans réseau ni signature réelle."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import release_first as release


class Publication(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.payload = {name: name.encode() for name in (*release.FILES, release.SIGNATURE)}
        for name, body in self.payload.items():
            (self.folder / name).write_bytes(body)
        self.entry = dict(tag_name=release.TAG, draft=True, prerelease=False, id=1,
                          target_commitish="sha", assets=[
                              dict(id=i, name=k, state="uploaded", size=len(v))
                              for i, (k,v) in enumerate(self.payload.items())])
        self.calls = []
        for mock in (patch.dict(os.environ, GITHUB_SHA="sha"),
                     patch("release_first.gh", side_effect=self.github),
                     patch("release_first.check_first")):
            mock.start()
            self.addCleanup(mock.stop)

    def github(self, *args):
        self.calls.append(args)
        if args[:2] == ("release", "upload"):
            self.assertNotIn("--clobber", args)
            return b""
        if "PATCH" in args:
            return json.dumps(dict(draft=False, tag_name=release.TAG))
        if "/assets/" in args[1]:
            return list(self.payload.values())[int(args[1].split("/")[-1])]
        return json.dumps([self.entry])

    def test_check_readback_before_one_publication(self):
        release.publish(self.folder)
        self.assertIn("PATCH", self.calls[-1])
        self.assertEqual(sum("PATCH" in c for c in self.calls), 1)
        self.assertEqual(sum("/assets/" in c[1] for c in self.calls), 3)

    def test_existing_or_different_draft(self):
        with self.assertRaises(ValueError):
            release.stage(self.folder)
        for key, value in (("target_commitish","other"), ("draft",False), ("tag_name","other")):
            with patch.dict(self.entry, {key:value}), self.assertRaises(ValueError):
                release.publish(self.folder)
        self.assertTrue(all(c[0] == "api" and "PATCH" not in c for c in self.calls))

    def test_modified_upload_never_made_public(self):
        self.payload[release.SIGNATURE] = b"x"*len(self.payload[release.SIGNATURE])
        with self.assertRaises(ValueError):
            release.publish(self.folder)
        self.assertFalse(any("PATCH" in c for c in self.calls))

    def test_extra_file_rejected(self):
        self.entry["assets"].append(dict(name="table.parquet"))
        with self.assertRaises(ValueError):
            release.retrieve(self.folder / "copy", signed=True)
        self.assertEqual(len(self.calls), 1)

    def test_unsigned_draft_before_signing(self):
        self.entry["assets"].pop()
        copy = self.folder / "copy"
        release.retrieve(copy)
        self.assertEqual(set(p.name for p in copy.iterdir()), set(release.FILES))
        release.check_first.assert_called_once_with(copy, signed=False)
