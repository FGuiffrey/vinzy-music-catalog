"""Contrôles mensuels fictifs sans connexion, clé durable ni écriture GitHub."""
import datetime as dt
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import release_monthly as m
from monthly import Snapshot
from test_monthly import encode, rows
from years import ASSET, describe, write_candidate


class MonthlyRelease(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.old = self.root / "old"
        self.new = self.root / "new"
        self.previous = "years-v1-20240101"
        self.tag = "years-v1-20240302"
        self.data = rows(1001)
        payload = json.dumps(self.data).encode()
        self.snapshot = Snapshot(self.tag[-8:], "a"*40, len(payload), describe(payload)["sha256"],
                                 len(self.data), "b"*64)
        self.origin = dict(provider="huggingface", license="cc0-1.0", revision="a"*40,
                           declaredDumpSHA256="b"*64)
        write_candidate(self.previous[-8:], self.old, "0"*64, *encode(rows()))
        self.info = write_candidate(self.tag[-8:], self.new, self.snapshot.sha256,
                                    *encode(self.data), origin=self.origin)
        self.old_entry = dict(id=1, tag_name=self.previous, draft=False, prerelease=False,
                              assets=[dict(name=k, state="uploaded", size=64) for k in m.LIMITS])
        self.entries = [self.old_entry]
        self.assets = {}
        self.log = []
        for mock in (patch.object(m, "BASE_DATE", "20230101"),
                     patch.object(m.hub, "latest_after", return_value=self.snapshot),
                     patch.object(m, "gh", side_effect=self.github)):
            mock.start()
            self.addCleanup(mock.stop)

    def test_twice_weekly_wait_late_recovery_no_archive(self):
        with patch.object(m, "read_public_header", return_value="20240101"), \
             patch.object(m.hub, "latest_after", return_value=None) as latest, \
             patch.object(m.hub, "fetch") as fetch:
            self.assertEqual(m.availability(dt.date(2024, 1, 21)), "current")
            latest.assert_not_called()
            self.assertEqual(m.availability(dt.date(2024, 2, 1)), "waiting")
            self.assertEqual(m.availability(dt.date(2024, 2, 25)), "waiting")
            self.assertEqual(m.availability(dt.date(2024, 2, 26)), "late")
            self.assertEqual(m.availability(dt.date(2024, 3, 1)), "late")
            latest.return_value = self.snapshot
            self.assertEqual(m.availability(dt.date(2024, 3, 4)), "ready")
            fetch.assert_not_called()

    def test_probe_verifies_unsigned_or_mixed_header_before_source(self):
        def read(opener, url, limit, output, exact):
            self.assertNotIn(ASSET, url)
            output.write(bytes(64) if exact else (self.new / m.MANIFEST).read_bytes())
        with patch.object(m, "receive", side_effect=read) as client, \
             self.assertRaises(subprocess.CalledProcessError):
            m.availability(dt.date(2024, 4, 1))
        self.assertEqual(client.call_count, 2)
        m.hub.latest_after.assert_not_called()

    def test_gate(self):
        env = dict(GITHUB_REF="refs/heads/main", GITHUB_WORKFLOW_REF=m.WORKFLOW,
                   GITHUB_EVENT_NAME="schedule", CATALOG_MODE="publish")
        m.gate(env, True)
        for key in env:
            with self.assertRaises(ValueError):
                m.gate({**env, key: "unexpected"}, True)
        env["GITHUB_EVENT_NAME"] = "workflow_dispatch"
        m.gate(env, False)
        with self.assertRaises(ValueError):
            m.gate(env, True)

    @patch("builtins.print")
    def test_prepare_gap_late_current(self, _log):
        def seed(session, folder):
            session.install(self.old)
        def fetch(_, path):
            path.write_bytes(json.dumps(self.data).encode())
        dest = self.root / "ready"
        with patch.object(m, "download_reference"), patch.object(m, "compare_public"), patch.object(m, "import_signed", seed), \
             patch.object(m.hub, "latest_after") as latest, patch.object(m.hub, "fetch", fetch), \
             patch("monthly.parquet_rows", lambda p: json.loads(p.read_bytes())):
            self.assertEqual(m.prepare(dest, dt.date(2024, 1, 21)), "current")
            latest.assert_not_called()
            latest.return_value = None
            self.assertEqual(m.prepare(dest, dt.date(2024, 2, 28)), "late")
            self.assertFalse(dest.exists())
            latest.return_value = self.snapshot
            self.assertEqual(m.prepare(dest, dt.date(2024, 4, 6)), "ready")
            self.assertEqual(m.validate(dest, self.old), self.info)

    @patch("builtins.print")
    def test_recovery_after_four_months(self, _log):
        confirm = m.compare_public
        payloads, sources = {}, {}
        for month in range(2, 6):
            date = f"2024{month:02d}01"
            data = rows(1000 + (month - 1) * 13)
            raw = json.dumps(data).encode()
            payloads[date] = raw
            sources[date] = Snapshot(date, "a"*40, len(raw), describe(raw)["sha256"], len(data), "b"*64)
        dest = self.root / "ready"
        tags = [dict(name=date) for date in sources]
        m.hub.latest_after.return_value = sources["20240501"]
        with (patch.object(m, "download_reference"), patch.object(m, "compare_public"),
              patch.object(m, "import_signed", lambda session, _: session.install(self.old)),
              patch.object(m.hub, "read_tags", return_value=tags),
              patch.object(m.hub, "resolve_tag", lambda date, *_: sources[date]),
              patch.object(m.hub, "fetch", side_effect=lambda s, path: path.write_bytes(payloads[s.date])) as fetch,
              patch("monthly.parquet_rows", lambda p: json.loads(p.read_bytes()))):
            self.assertEqual(m.prepare(dest, dt.date(2024, 5, 6)), "ready")
            self.assertEqual(fetch.call_count, 4)
            self.assertIn("croissance du fichier", m.compare(self.old, dest)["alerts"])
            self.assertEqual(m.validate(dest, self.old)["date"], "20240501")
            history = dest / "history"
            self.assertEqual(len(list(history.iterdir())), 3)
            public = self.root / "public"
            (dest / m.SIGNATURE).write_bytes(bytes(64))
            shutil.copytree(dest, public, ignore=shutil.ignore_patterns("history"))
            self.assertEqual(set(p.name for p in public.iterdir()), set(m.LIMITS))
            self.assertTrue(m.already_published(public, dest))
            with patch.object(m, "receive", side_effect=lambda _, url, limit, output, exact:
                              output.write((public / url.split("/")[-1]).read_bytes())) as receive:
                confirm(public, dest)
                self.assertEqual(receive.call_count, 2)
            (dest / "extra").touch()
            with self.assertRaises(ValueError):
                m.already_published(public, dest)
            (dest / "extra").unlink()
            (dest / m.SIGNATURE).unlink()
            tags.pop(1)
            with self.assertRaises(ValueError):
                m.validate(dest, self.old)
            tags.append(dict(name="20240301"))
            tags.append(dict(name="20240302"))
            with self.assertRaises(ValueError):
                m.validate(dest, self.old)
            tags.pop()
            middle = history / "20240301" / ASSET
            middle.write_bytes(b"corrupt")
            with self.assertRaises(ValueError):
                m.validate(dest, self.old)
            shutil.rmtree(history)
            with self.assertRaises(ValueError):
                m.validate(dest, self.old)

    def test_bridge_calendar_and_bound(self):
        self.assertEqual(m.missing_months("20241231", "20250301"), ["202501", "202502"])
        self.assertEqual(m.missing_months("20241231", "20250101"), [])
        with self.assertRaises(ValueError):
            m.missing_months("20241231", "20260101")

    def test_source_stuck_on_unchanged_month(self):
        def seed(session, folder):
            session.install(self.old)
        with patch.object(m, "download_reference"), patch.object(m, "compare_public"), patch.object(m, "import_signed", seed), \
             patch.object(m, "trial", return_value={"status":"unchanged"}):
            self.assertEqual(m.prepare(self.new, dt.date(2024, 3, 10)), "unchanged")
            self.assertEqual(m.prepare(self.new, dt.date(2024, 4, 10)), "late")

    def test_ios_alias_must_serve_same_manifest_and_signature(self):
        (self.new / m.SIGNATURE).write_bytes(bytes(64))
        public = self.root / "public"
        shutil.copytree(self.new, public)
        def receive(opener, url, limit, output, exact):
            self.assertTrue(exact)
            self.assertIn("/releases/latest/download/", url)
            output.write((public / url.split("/")[-1]).read_bytes())
        with patch.object(m, "receive", side_effect=receive) as client:
            m.compare_public(public, self.new)
            self.assertEqual(client.call_count, 2)
        with patch.object(m, "receive"), self.assertRaises(ValueError):
            m.compare_public(public, self.new)

    def test_validate_rejects_source_change_or_extra_files(self):
        self.assertEqual(m.validate(self.new, self.old), self.info)
        with patch.object(m.hub, "latest_after", return_value=Snapshot(self.snapshot.date, "d"*40, 4,
                          self.snapshot.sha256, self.snapshot.records, "b"*64)), self.assertRaises(ValueError):
            m.validate(self.new, self.old)
        (self.new / "extra").write_text("extra")
        with self.assertRaises(ValueError):
            m.validate(self.new, self.old)

    def test_noncanonical_invalid_signature_and_damaged_payload(self):
        sig = self.new / m.SIGNATURE
        sig.write_bytes(bytes(64))
        with self.assertRaises(subprocess.CalledProcessError):
            m.validate(self.new, self.old, signed=True)
        sig.unlink()
        path = self.new / m.MANIFEST
        original = path.read_bytes()
        path.write_bytes(original + b" ")
        with self.assertRaises(ValueError):
            m.validate(self.new, self.old)
        path.write_bytes(original)
        (self.new / ASSET).write_bytes(b"bad")
        with self.assertRaises(ValueError):
            m.validate(self.new, self.old)

    def test_monthly_signer_denies_manual_and_mismatched_hash(self):
        env = dict(PATH=os.environ["PATH"], GITHUB_REPOSITORY=m.REPO, GITHUB_ACTIONS="true",
                   GITHUB_REF="refs/heads/main", GITHUB_WORKFLOW_REF=m.WORKFLOW,
                   CATALOG_MODE="publish", EXPECTED_MANIFEST="0"*64)
        for trigger in ("workflow_dispatch", "schedule"):
            result = subprocess.run(["node", str(Path(m.__file__).with_name("signature.mjs")),
                                     "sign-monthly", str(self.new)],
                                    env={**env, "GITHUB_EVENT_NAME":trigger}, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"AssertionError", result.stderr)
            self.assertFalse((self.new / m.SIGNATURE).exists())

    def stage(self):
        self.entries.append(dict(id=2, tag_name=self.tag, target_commitish="sha", draft=True,
                                 prerelease=False, name="Vinzy " + self.info["date"],
                                 author={"login":"github-actions[bot]"}, body=m.notes(self.info), assets=[]))

    def put(self, name):
        data = (self.new / name).read_bytes()
        key = len(self.assets) + 1
        self.assets[key] = data
        self.entries[-1]["assets"].append(dict(id=key, state="uploaded", name=name, size=len(data)))

    def github(self, *args):
        self.log.append(args)
        self.assertNotIn("--clobber", args)
        if args[:2] == ("release", "create"):
            self.assertEqual(args[2], self.tag)
            self.assertIn("--draft", args)
            self.stage()
            return b""
        if args[:2] == ("release", "upload"):
            for path in args[3:args.index("--repo")]:
                self.put(Path(path).name)
            return b""
        if args[1] == m.BASE + "/latest":
            return json.dumps(self.old_entry)
        if "--paginate" in args:
            return json.dumps([[entry] for entry in self.entries])
        if "/assets/" in args[1]:
            return self.assets[int(args[1].split("/")[-1])]
        if "PATCH" in args:
            self.assertEqual(args[3], m.BASE + "/2")
            self.entries[-1]["draft"] = False
            return json.dumps(self.entries[-1])
        self.fail("Commande imprévue")

    def publish(self):
        (self.new / m.SIGNATURE).write_bytes(bytes(64))
        m.publish(self.new, self.info, self.previous, "sha")

    def test_new_and_replay(self):
        self.publish()
        self.assertFalse(self.entries[-1]["draft"])
        self.assertEqual(len(self.assets), 3)
        self.assertEqual(sum("/assets/" in cmd[1] for cmd in self.log), 3)
        with self.assertRaises(ValueError):
            self.publish()
        self.assertEqual(sum("PATCH" in cmd for cmd in self.log), 1)

    def test_lost_publish_response_and_different_signature(self):
        (self.new / m.SIGNATURE).write_bytes(bytes(64))
        published = self.root / "published"
        shutil.copytree(self.new, published)
        self.assertFalse(m.already_published(self.old, self.new))
        self.assertTrue(m.already_published(published, self.new))
        (self.new / m.SIGNATURE).write_bytes(bytes([1])*64)
        with self.assertRaises(ValueError):
            m.already_published(published, self.new)
        self.assertFalse(self.log)

    def test_partial_draft_resumes_without_replacing(self):
        self.stage()
        self.put(ASSET)
        self.publish()
        self.assertEqual(len(self.assets), 3)
        self.assertNotIn("create", [cmd[1] for cmd in self.log])

    def test_different_draft_never_published(self):
        self.stage()
        self.put(ASSET)
        self.assets[1] = b"x"*len(self.assets[1])
        with self.assertRaises(ValueError):
            self.publish()
        self.assertTrue(all(cmd[0] == "api" and "PATCH" not in cmd for cmd in self.log))

    def test_twelve_editions_protected_legacy_interrupted_and_repeat(self):
        names = [f"years-v1-2024{month:02}01" for month in range(1, 13)]
        history = [{**self.old_entry, "tag_name": tag} for tag in names]
        history.append({**self.old_entry, "draft": True, "tag_name": "years-v1-20250101"})
        verified = []
        report = m.retention_plan(history, names[-1], [names[0]], verified.append)
        self.assertEqual(report["keep"], [names[0]] + names[-3:])
        self.assertEqual(verified, report["keep"])
        self.assertEqual(report["review"], names[1:-3])
        def broken(tag):
            if tag == names[-2]:
                raise ValueError("archive endommagée")
        with self.assertRaises(ValueError):
            m.retention_plan(history, names[-1], [names[0]], broken)
        with self.assertRaises(ValueError):
            m.retention_plan(history, names[-2], [names[0]], verified.append)
        retained = [row for row in history if row["tag_name"] not in report["review"]]
        self.assertEqual(m.retention_plan(retained, names[-1], [names[0]], verified.append)["review"], [])
        self.assertEqual(len(history), 13)
        self.assertFalse(self.log)

    def test_later_publication_or_foreign_draft(self):
        self.stage()
        for change in (dict(body="private"), dict(author={"login":"human"}), dict(name="other"),
                       dict(target_commitish="other"), dict(prerelease=True),
                       dict(draft=False, tag_name="years-v1-20240401")):
            with patch.dict(self.entries[-1], change), self.assertRaises(ValueError):
                self.publish()
        self.assertTrue(all(cmd[0] == "api" and "PATCH" not in cmd for cmd in self.log))

    @patch.object(m, "BASE_DATE", "20240101")
    def test_cleanup_rechecks_identity_and_preserves_four_editions(self):
        rows = [dict(self.old_entry, id=i, updated_at="stable", name=f"Vinzy 2024{i:02}01",
                     author={"login": "github-actions[bot]"}, tag_name=f"years-v1-2024{i:02}01",
                     assets=[dict(a, id=j+1) for j,a in enumerate(self.old_entry["assets"])])
                for i in range(1, 7)]
        current = rows[-1]["tag_name"]
        plan = m.retention_plan(rows, current, [rows[0]["tag_name"]], lambda tag: None)
        env = dict(GITHUB_REF="refs/heads/main", GITHUB_WORKFLOW_REF=m.WORKFLOW,
                   GITHUB_EVENT_NAME="schedule", CATALOG_MODE="publish", CATALOG_CLEANUP="enabled")
        def clean():
            m.prune_one(rows, current, plan, lambda tag: self.new)
        with patch.dict(os.environ, env), patch.object(m, "check_assets", return_value=set()), \
                patch.object(m, "gh") as api, patch.object(m, "releases") as inventory:
            for field, value in [("GITHUB_EVENT_NAME","push"),("GITHUB_EVENT_NAME","workflow_dispatch"),
                                 ("CATALOG_MODE","check"),("CATALOG_CLEANUP","off")]:
                with patch.dict(os.environ, {field:value}), self.assertRaises(ValueError):
                    clean()
            for change in (dict(immutable=True), dict(author={"login":"other"}), dict(name="manual")):
                with patch.dict(rows[1], change), self.assertRaises(ValueError):
                    clean()
            inventory.return_value = rows[:-1]
            with self.assertRaises(ValueError):
                clean()
            api.assert_not_called()
            inventory.return_value = rows
            api.return_value = json.dumps(rows[1])
            with self.assertRaises(ValueError):
                clean()
            api.side_effect = [json.dumps(rows[-1]),json.dumps(dict(rows[1],id=99))]
            with self.assertRaises(ValueError):
                clean()
            self.assertFalse(any("DELETE" in c.args for c in api.call_args_list))
            inventory.side_effect = [rows, rows[:1]+rows[2:]]
            api.side_effect = [json.dumps(rows[-1]),json.dumps(rows[1]),b""]
            clean()
            api.assert_called_with("api","--method","DELETE",m.BASE+"/2")
