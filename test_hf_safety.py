"""Contrôles mensuels sur réponses Hugging Face fictives, sans accès réseau."""
import datetime as dt
import io
import json
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import Mock, patch

import huggingface as hub


def tag(date):
    return {"name": date, "ref": "refs/tags/" + date, "targetCommit": "d" * 40}


class EditionSelection(unittest.TestCase):
    today = dt.date(2024, 6, 9)
    previous = "20240101"

    def resolve(self, tags):
        return hub.latest_after(self.previous, self.today,
                                Mock(return_value=json.dumps({"tags": tags})))

    def test_delayed_or_same_month(self):
        for date in ["20231201", self.previous, "20240102"]:
            self.assertIsNone(self.resolve([tag("other"), tag(date)]))

    def test_pinned_once_after_gap(self):
        date = "20240502"
        tags = [tag(date), tag("other"), tag("20240301"), tag(self.previous)]
        card = ('---\nlicense: cc0-1.0\ndiscogs_dump: "20240502"\n---\n'
                '3 records from `discogs_20240502_masters.xml.gz`\n'
                '- File: `discogs_20240502_masters.xml.gz`\n'
                '- SHA-256: `' + "b" * 64 + '`\n- Checksum file: match\n')
        files = [dict(type="file", path=hub.TABLE, size=7, lfs=dict(size=7, oid="a"*64))]
        read = Mock(side_effect=[json.dumps({"tags": tags}), card, json.dumps(files)])
        result = hub.latest_after(self.previous, self.today, read)
        self.assertEqual((result.date, result.revision), (date, "d" * 40))
        self.assertEqual([call.args[0] for call in read.call_args_list], [
            hub.API + "/refs", hub.HUB + "/raw/" + result.revision + "/data/masters/README.md",
            hub.API + "/tree/" + result.revision + "/data/masters"])

    def test_no_fallback_to_older_edition_after_anomaly(self):
        good = tag("20240301")
        newest = tag("20240501")
        for tags in [[], [tag("latest")], [3], [good, tag("20240532")],
                     [good, tag("20240610")], [good, newest, newest],
                     [good, dict(newest, targetCommit="main")],
                     [good, dict(newest, ref="refs/heads/main")]]:
            with self.subTest(tags=tags), self.assertRaises(ValueError):
                self.resolve(tags)
        read = Mock(side_effect=[json.dumps({"tags": [good, newest]}), "invalid"])
        with self.assertRaises(ValueError):
            hub.latest_after(self.previous, self.today, read)
        self.assertEqual(read.call_count, 2)

    def test_invalid_ref_list(self):
        for payload in ['{}', '[]', '{"tags": {}, "tags": []}', '{"tags": "bad"}']:
            with self.assertRaises(ValueError):
                hub.latest_after(self.previous, self.today, Mock(return_value=payload))


class RedirectSafety(unittest.TestCase):
    def test_each_redirect_checked_before_following(self):
        handler = hub.HubRedirects()
        self.assertLessEqual(handler.max_redirections, 5)
        request = urllib.request.Request(hub.HUB)
        for host in ["us.aws.cdn.hf.co", "cas-bridge.xethub.hf.co", "cdn-lfs.huggingface.co", "huggingface.co"]:
            url = "https://" + host + "/fixture"
            redirect = handler.redirect_request(request, io.BytesIO(), 302, "", {}, url)
            self.assertEqual(redirect.full_url, url)
        with self.assertRaises(ValueError):
            handler.redirect_request(request, io.BytesIO(bytes(65_537)), 302, "", {}, hub.HUB)
        for url in ["http://huggingface.co/x", "https://huggingface.co.invalid/x",
                    "https://huggingface.co@elsewhere.invalid/x", "https://huggingface.co:81/x",
                    "https://other.hf.co/x", "file:///tmp/x"]:
            with self.subTest(url=url), self.assertRaises(ValueError):
                handler.redirect_request(request, io.BytesIO(), 302, "", {}, url)

    @patch("huggingface.remote_only")
    @patch("urllib.request.build_opener")
    def test_unsafe_final_host_or_truncated_download(self, builder, _guard):
        source = hub.Snapshot("20240201", "a" * 40, 4, "b" * 64, 1, "c" * 64)
        for url, data in [("https://elsewhere.invalid/x", b"1234"),
                          (hub.HUB, b"123"), (hub.HUB, b"12345")]:
            with self.subTest(url=url, size=len(data)), tempfile.TemporaryDirectory() as work:
                response = io.BytesIO(data)
                response.url = url
                response.status = 200
                builder.return_value.open.return_value = response
                with self.assertRaises(ValueError):
                    hub.fetch(source, Path(work) / "table")
                self.assertIsInstance(builder.call_args.args[0], hub.HubRedirects)

    @patch("huggingface.remote_only")
    @patch("urllib.request.build_opener")
    def test_metadata_fails_closed(self, builder, _guard):
        for url, link in [("https://other.invalid", ""), (hub.HUB, 'rel="next"'),
                          (hub.API, 'REL = next')]:
            response = io.BytesIO(b"metadata")
            response.url = url
            response.status = 200
            response.headers = {"Link": link}
            builder.return_value.open.return_value = response
            with self.assertRaises(ValueError):
                hub.metadata(hub.API)
        builder.return_value.open.side_effect = OSError("private-temporary-url")
        with self.assertRaises(ValueError) as error:
            hub.metadata(hub.API)
        self.assertNotIn("private-temporary-url", str(error.exception))


@patch("huggingface.remote_only")
@patch("urllib.request.build_opener")
class DirectorySafety(unittest.TestCase):
    host = "new.eu-2.cdn.hf.co"

    def setUp(self):
        hub.listed_hosts.cache_clear()
        self.addCleanup(hub.listed_hosts.cache_clear)

    def serve(self, builder, body, url=hub.DIRECTORY):
        response = io.BytesIO(body)
        response.url = url
        response.status = 200
        builder.return_value.open.return_value = response

    def test_exact_download_domains_only(self, builder, _guard):
        self.serve(builder, json.dumps(dict(
            cdnDomains=[self.host, "evil.test", "huggingface.co.evil.test", "*.hf.co"],
            lfsDomains=["files.huggingface.co", "s3.us-east-1.amazonaws.com"],
            hubDomains=["admin.hf.co"])).encode())
        handler = hub.HubRedirects(table=True)
        request = urllib.request.Request(hub.HUB)
        for host in (self.host, "files.huggingface.co"):
            url = "https://" + host + "/table"
            with self.assertRaises(ValueError):
                hub.check_url(url)
            redirect = handler.redirect_request(request, io.BytesIO(), 302, "", {}, url)
            hub.check_url(redirect.full_url, table=True)
        for host in ("fake.hf.co", "admin.hf.co", "evil.test", "huggingface.co.evil.test",
                     "s3.us-east-1.amazonaws.com", self.host + ":443", self.host + ".evil.test",
                     "user@" + self.host, "127.0.0.1", "x." + self.host, "*.hf.co"):
            with self.subTest(host=host), self.assertRaises(ValueError):
                handler.redirect_request(request, io.BytesIO(), 302, "", {}, "https://" + host)
        with self.assertRaises(ValueError):
            hub.check_url("http://" + self.host, table=True)
        builder.return_value.open.assert_called_once_with(hub.DIRECTORY, timeout=10)
        self.assertIsInstance(builder.call_args.args[0], hub.NoRedirect)
        with self.assertRaises(ValueError):
            hub.NoRedirect().redirect_request(request, io.BytesIO(), 302, "", {}, hub.HUB)

    def test_unavailable_directory_keeps_known_routes(self, builder, _guard):
        valid = json.dumps(dict(cdnDomains=[self.host])).encode()
        for body in [b"{}", b"{", b'{"cdnDomains":[],"cdnDomains":[]}', b'{"lfsDomains":[3]}',
                     valid + b" " * hub.DIRECTORY_LIMIT, valid]:
            hub.listed_hosts.cache_clear()
            self.serve(builder, body, hub.HUB if body == valid else hub.DIRECTORY)
            with self.assertRaises(ValueError):
                hub.check_url("https://" + self.host, table=True)
        hub.listed_hosts.cache_clear()
        builder.return_value.open.side_effect = TimeoutError("temporary-url")
        with self.assertRaises(ValueError) as failure:
            hub.check_url("https://" + self.host, table=True)
        self.assertNotIn("temporary-url", str(failure.exception))
        hub.check_url("https://us.aws.cdn.hf.co/master", table=True)

    def test_known_route_does_not_consult_directory(self, builder, _guard):
        hub.check_url("https://us.aws.cdn.hf.co/master", table=True)
        builder.assert_not_called()
