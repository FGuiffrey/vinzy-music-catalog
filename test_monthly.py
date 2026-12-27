import io
import json
import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import huggingface as hub
import remote_trial
from monthly import Snapshot, read_batches, trial
from simulate import Simulation, read_checked
from years import ASSET, YearIndex, describe, write_candidate


def rows(n=1000):
    return [(i, 1950 + i % 60) for i in range(1, n + 1)]


def encode(data):
    index = YearIndex(2024)
    for key, year in data:
        index.add(key, "" if year is None else str(year))
    return index.close()


def table(path):
    return json.loads(path.read_bytes())


class Monthly(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.session = Simulation(self.root)
        self.old = "20240101"
        self.new = "20240201"
        write_candidate(self.old, self.root / "seed", "0" * 64, *encode(rows()))
        self.session.install(self.root / "seed")
        self.before = set(self.root.iterdir())
        self.data = rows(1001)
        self.fetch = Mock(side_effect=lambda source, path: path.write_bytes(self.payload()))
        self.resolve = Mock(side_effect=self.snapshot)

    def payload(self):
        return json.dumps(self.data).encode()

    def snapshot(self, date):
        return Snapshot(date, "a" * 40, len(self.payload()), describe(self.payload())["sha256"],
                        len(self.data), "b" * 64)

    def simulate(self, date=None, **options):
        return trial(self.session, date or self.new, self.resolve, self.fetch,
                     read_parquet=table, **options)

    def intact(self):
        self.assertEqual(self.before, set(self.root.iterdir()))
        self.assertEqual(list(self.session.valid), [self.old])
        self.assertEqual(read_checked(self.root / self.old)[0], self.session.valid[self.old])

    def test_one_download(self):
        result = self.simulate()
        self.resolve.assert_called_once_with(self.new)
        self.fetch.assert_called_once()
        self.assertEqual(result["changes"]["added"], 1)
        folder = self.root / self.new
        info, _ = read_checked(folder)
        self.assertEqual(info["origin"]["provider"], "huggingface")
        self.assertEqual(info["origin"]["license"], "cc0-1.0")
        self.assertEqual(set(p.name for p in folder.iterdir()), {ASSET, "manifest.json"})
        self.assertEqual(set(self.root.iterdir()), self.before | {folder})
        subprocess.run(["node", str(Path(__file__).with_name("signature.mjs")),
                        "check-payload", str(folder)], check=True)

    def test_bad_metadata_before_download(self):
        for change in (dict(date=self.old), dict(revision="main"), dict(size=300_000_000),
                       dict(sha256=""), dict(records=0)):
            self.resolve.side_effect = None
            self.resolve.return_value = replace(self.snapshot(self.new), **change)
            self.assertEqual(self.simulate()["phase"], "metadata")
            self.fetch.assert_not_called()
            self.intact()

    def test_digest_mismatch_same_size(self):
        self.fetch.side_effect = lambda _, p: p.write_bytes(self.payload().replace(b"1951", b"1952"))
        self.assertEqual(self.simulate()["phase"], "table")
        self.intact()

    def test_quality_alert_preserves_reference(self):
        self.data = rows(990)
        self.assertEqual(self.simulate()["phase"], "quality")
        self.intact()

    def test_missing_one_row(self):
        self.resolve.side_effect = lambda d: replace(self.snapshot(d), records=1002)
        self.assertEqual(self.simulate()["phase"], "table")
        self.intact()

    def test_reference_disagrees(self):
        self.assertEqual(self.simulate(expected_index="c" * 64)["phase"], "reference")
        self.intact()

    def test_unavailable_then_recover_after_gap(self):
        self.resolve.side_effect = TimeoutError("secret URL")
        with patch.object(self.session, "clean", side_effect=AssertionError):
            for _ in range(2):
                result = self.simulate()
                self.assertEqual(result["status"], "retained")
                self.assertNotIn("secret", json.dumps(result))
                self.fetch.assert_not_called()
                self.intact()
        self.resolve.side_effect = self.snapshot
        self.assertEqual(self.simulate("20240501")["status"], "installed")
        self.assertEqual(sorted(self.session.valid), [self.old, "20240501"])
        with self.assertRaises(ValueError):
            self.simulate()
        self.fetch.assert_called_once()

    def test_partial_transfer_cleanup(self):
        def fail(source, path):
            path.write_bytes(b"partial")
            raise TimeoutError
        self.fetch.side_effect = fail
        self.assertEqual(self.simulate()["phase"], "download")
        self.fetch.assert_called_once()
        self.intact()

    def test_invalid_rows(self):
        for data in [[(1, 2000), (1, 2001)], [(1, "abc")], [(0, 1990)], [(1, None)]]:
            self.data = data
            self.assertEqual(self.simulate()["status"], "retained")
            self.intact()

    def test_no_rotation_or_new_date_when_unchanged(self):
        self.data = rows()
        self.assertEqual(self.simulate(), dict(status="unchanged", date=self.old))
        self.intact()

    def test_interrupt_and_storage_errors(self):
        with patch.object(self.session, "install", side_effect=OSError):
            with self.assertRaises(OSError):
                self.simulate()
        self.intact()
        self.fetch.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.simulate()
        self.intact()

    def test_damaged_reference_stops_before_request(self):
        (self.root / self.old / ASSET).write_bytes(b"broken")
        with self.assertRaises(ValueError):
            self.simulate()
        self.resolve.assert_not_called()

    def test_bootstrap_requires_anchor(self):
        self.session.valid.clear()
        with self.assertRaises(ValueError):
            self.simulate()
        self.resolve.assert_not_called()
        self.data += [(1002, None), (1003, 2040)]
        result = self.simulate(expected_index=describe(encode(self.data)[0])["sha256"])
        self.assertEqual(result["status"], "installed")
        info = self.session.valid[self.new]
        self.assertEqual((info["known"], info["unknown"], info["future"]), (1001, 1, 1))

    def test_bad_signature_never_restarts_bootstrap(self):
        folder = self.root / "seed"
        (folder / "manifest.sig").write_bytes(bytes(64))
        with patch("remote_trial.resolve") as resolve, self.assertRaises(subprocess.CalledProcessError):
            remote_trial.run(self.session, remote_trial.BASE_DATE, folder)
        resolve.assert_not_called()
        self.intact()

    def test_signed_reference_supplied_when_resuming(self):
        folder = self.root / "seed"
        (folder / "manifest.sig").write_bytes(bytes(64))
        anchor = read_checked(folder)[0]["index"]["sha256"]
        runner = Simulation(self.root / "run")
        runner.root.mkdir()
        with patch("remote_trial.BASE_DATE", self.old), patch("remote_trial.BASE_INDEX", anchor), \
                patch("remote_trial.subprocess.run") as verify, patch("remote_trial.resolve", self.resolve), \
                patch("remote_trial.fetch", self.fetch), patch("monthly.parquet_rows", table):
            result = remote_trial.run(runner, self.new, folder)
            verify.assert_called_once()
            self.assertIn("verify", verify.call_args.args[0])
            self.fetch.assert_called_once()
        self.assertEqual(result["status"], "installed")
        self.assertEqual(sorted(runner.valid), [self.old, self.new])

    def test_bootstrap_complete(self):
        runner = Simulation(self.root / "run")
        runner.root.mkdir()
        anchor = describe(encode(self.data)[0])["sha256"]
        with patch("remote_trial.BASE_DATE", self.new), patch("remote_trial.BASE_INDEX", anchor), \
                patch("remote_trial.resolve", self.resolve), patch("remote_trial.fetch", self.fetch), \
                patch("monthly.parquet_rows", table):
            result = remote_trial.run(runner, self.new)
            self.fetch.assert_called_once()
        self.assertEqual(result["status"], "installed")
        self.assertEqual(result["index"]["sha256"], anchor)

    def test_parquet_projection_and_schema(self):
        file = Mock()
        file.schema_arrow.names = ["id", "title", "year"]
        file.schema_arrow.field.return_value.type = "int32"
        batch = Mock()
        batch.column.side_effect = lambda name: Mock(
            to_pylist=lambda: {"id": [10, 4], "year": [1980, None]}[name])
        file.iter_batches.return_value = [batch]
        self.assertEqual(list(read_batches(file)), [(10, 1980), (4, None)])
        file.iter_batches.assert_called_once_with(columns=["id", "year"], batch_size=32768)
        file.schema_arrow.names.append("year")
        with self.assertRaises(ValueError):
            list(read_batches(file))


class Hub(unittest.TestCase):
    def setUp(self):
        self.date = "20240101"
        self.commit = "d" * 40
        self.tags = [{"name": self.date, "ref": "refs/tags/" + self.date, "targetCommit": self.commit}]
        self.card = ('---\nlicense: cc0-1.0\ndiscogs_dump: "20240101"\n---\n'
                     '2,000 records from `discogs_20240101_masters.xml.gz`\n'
                     '- File: `discogs_20240101_masters.xml.gz` (50 bytes)\n'
                     '- SHA-256: `' + "b" * 64 + '`\n- Checksum file: match\n')
        self.files = [dict(type="file", path=hub.TABLE, size=7, lfs=dict(size=7, oid="a"*64))]

    def resolve(self):
        read = Mock(side_effect=[json.dumps({"tags": self.tags}), self.card, json.dumps(self.files)])
        source = hub.resolve(self.date, read)
        for call in read.call_args_list[1:]:
            self.assertIn(self.commit, call.args[0])
        return source

    def test_resolve_and_pinned_fetch(self):
        source = self.resolve()
        self.assertEqual(source.records, 2000)
        env = dict(GITHUB_ACTIONS="true", GITHUB_REPOSITORY="FGuiffrey/vinzy-music-catalog",
                   RUNNER_ENVIRONMENT="github-hosted")
        with tempfile.TemporaryDirectory() as work, patch.dict(os.environ, env), \
                patch("urllib.request.build_opener") as builder:
            network = builder.return_value.open
            response = io.BytesIO(b"fixture")
            response.url = "https://cas-bridge.xethub.hf.co/fixture"
            response.status = 200
            network.return_value = response
            hub.fetch(source, Path(work) / "table")
            self.assertEqual(network.call_args.args[0], f"{hub.HUB}/resolve/{self.commit}/{hub.TABLE}")

    def test_no_network_outside_runner(self):
        with patch.dict(os.environ, {}, clear=True), patch("urllib.request.build_opener") as network:
            with self.assertRaises(ValueError):
                hub.resolve(self.date)
            with self.assertRaises(ValueError):
                hub.fetch(self.resolve(), Path("unused"))
            network.assert_not_called()

    def test_wrong_license_date_or_provenance(self):
        card = self.card
        for key in ["cc0-1.0", "20240101", "masters.xml.gz", "match", "SHA-256"]:
            self.card = card.replace(key, "other")
            with self.assertRaises(ValueError):
                self.resolve()

    def test_absent_or_ambiguous_revision(self):
        tag = self.tags[0]
        for tags in [[], [tag, tag], [dict(tag, targetCommit="main")]]:
            self.tags = tags
            with self.assertRaises(ValueError):
                self.resolve()

    def test_split_table_or_inconsistent_size(self):
        entry = self.files[0]
        for files in [[entry, dict(entry, path=hub.TABLE.replace("00000", "00001"))],
                      [dict(entry, size=6)], []]:
            self.files = files
            with self.assertRaises(ValueError):
                self.resolve()
