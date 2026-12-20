import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from xml.etree.ElementTree import ParseError

from feed_import import merge, parse
from public_feed import MAX_BYTES, _public, fetch
from sources import collect


HERE = Path(__file__).resolve().parent
NOW = "2026-12-17T10:00:00+09:00"
LATER = "2026-12-17T10:01:00+09:00"
END = "2026-12-17T10:05:00+09:00"
BASE = dict(kind="disclosure", source="가상 공시", symbol="005930", id="D1",
            title="생산 계획", occurred=NOW, collected=NOW, available=NOW)


def example(name, fmt, kind, captured):
    return parse((HERE/"examples"/name).read_bytes(), fmt, source="가상 "+kind, kind=kind,
                 symbol="005930", captured=captured, archive=True)


def news(data, fmt="json", **kwargs):
    return parse(data, fmt, source="가상 뉴스", kind="news", symbol="005930", captured=NOW, **kwargs)


class Collection(unittest.TestCase):
    def test_merge_by_explicit_story_not_by_changing_headlines(self):
        d = dict(BASE, event_id="story")
        n = dict(d, kind="news", source="가상 뉴스", title="뉴스로 보도된 공시", available=LATER)
        s = dict(d, kind="sns", source="가상 SNS", title="공시 공유", available=END)
        data = [s, n, d, dict(d, collected=LATER, available=LATER)]
        initial = collect(data, NOW)
        self.assertEqual(initial, collect([d], NOW))
        midway = collect(data, LATER)
        self.assertEqual(midway["duplicates"], 2)
        final = collect(data, END)
        self.assertEqual(final, collect(reversed(data), END))
        self.assertEqual(final["duplicates"], 3)
        event, = final["events"]
        self.assertEqual(event["title"], d["title"])
        self.assertEqual(event["available"], NOW)
        self.assertEqual([r["kind"] for r in event["evidence"]], ["disclosure", "news", "sns"])

    def test_incremental_disclosure_news_social_examples(self):
        records = (example("disclosure.json", "json", "disclosure", NOW)
                   + example("news.rss", "rss", "news", NOW)
                   + example("sns.atom", "atom", "sns", END))
        self.assertEqual(collect(records, NOW)["duplicates"], 1)
        event, = collect(records, END)["events"]
        self.assertEqual(len(event["evidence"]), 3)
        self.assertEqual([e["occurred"][11:16] for e in event["evidence"]], ["09:58", "09:59", "10:01"])

    def test_implicit_identity_has_date_symbol_boundaries(self):
        events = [BASE, dict(BASE, id="2", title="생산   계획"), dict(BASE, id="3", symbol="000660"),
                  dict(BASE, id="4", occurred=NOW.replace("-17", "-16"))]
        result = collect(events, NOW)
        self.assertEqual(len(result["events"]), 3)
        self.assertEqual(result["duplicates"], 1)
        self.assertEqual(result, collect(reversed(events), NOW))

    def test_late_conflicting_mapping_cannot_change_past(self):
        a = dict(BASE, event_id="one")
        b = dict(a, kind="news", symbol="000660", available=END)
        self.assertEqual(collect([a, b], NOW), collect([a], NOW))
        result = collect([a, b], END)
        self.assertEqual(result["events"], [])
        self.assertIn("종목코드", result["rejected"][0]["reason"])
        self.assertEqual(result["duplicates"], 0)

    def test_conflicting_original_quarantines_every_affected_story(self):
        a, b = dict(BASE, event_id="a"), dict(BASE, event_id="b", title="서로 다른 두 번째 내용")
        c = dict(BASE, id="other", event_id="c")
        result = collect([a, b, c], NOW)
        self.assertEqual([r["event_id"] for r in result["events"]], ["c"])
        self.assertEqual([r["event_id"] for r in result["rejected"]], ["a", "b"])

    def test_only_valid_visible_records_and_allowlisted_fields(self):
        bad = [dict(BASE, symbol=["005930"]), dict(BASE, symbol="00593A"), dict(BASE, title=" "),
               dict(BASE, source=""), dict(BASE, kind="na"), dict(BASE, collected=LATER),
               dict(BASE, available=""), dict(BASE, id=7), dict(BASE, event_id="")]
        report = collect([*bad, dict(BASE, secret="forbidden", action="buy")], END)
        self.assertEqual(len(report["rejected"]), len(bad))
        self.assertEqual(len(report["events"]), 1)
        self.assertNotIn("forbidden", json.dumps(report))
        self.assertNotIn("action", json.dumps(report))
        self.assertEqual(collect([dict(BASE, id="", available=END)], NOW)["rejected"], [])
        self.assertEqual(collect([dict(BASE, collected=END, available="")], NOW)["rejected"], [])
        with self.assertRaises(ValueError):
            collect([BASE], NOW[:-6])


class Import(unittest.TestCase):
    def test_ingest_order_is_local_and_preserves_receipt_precision(self):
        received = "2026-12-17T10:00:00.960123+09:00"
        raw = dict(BASE, collected=received, available=received, ingest_seq=7)
        raw.pop("kind")
        raw.pop("source")
        blob = json.dumps([raw]).encode()
        saved, = parse(blob, "json", source="공시", kind="news", symbol="005930",
                       captured=received, archive=True)
        self.assertEqual(saved["available"], received)
        self.assertEqual(saved["ingest_seq"], 7)
        live, = parse(blob, "json", source="공시", kind="news", symbol="005930", captured=received)
        self.assertNotIn("ingest_seq", live)
        self.assertEqual(live["collected"], received)
        self.assertFalse(collect([saved], NOW)["events"])
        self.assertEqual(collect([live], received, cutoff_seq=7)["events"], [])
        self.assertEqual(collect([saved], received, cutoff_seq=6)["events"], [])
        self.assertEqual(collect([saved], received, cutoff_seq=7)["events"][0]["evidence"], [saved])

    def test_earlier_receipt_wins_before_source_and_id_tiebreakers(self):
        one = dict(BASE, id="B", event_id="e", ingest_seq=1)
        two = dict(BASE, id="A", event_id="e", ingest_seq=2)
        event, = collect([two, one], NOW, cutoff_seq=2)["events"]
        self.assertEqual([e["id"] for e in event["evidence"]], ["B", "A"])
        with self.assertRaises(ValueError):
            collect([one], NOW, cutoff_seq=True)

    def test_local_jsonl_retains_reception_times_online_clock_is_local(self):
        raw = dict(id="1", title="소식", occurred="2026-12-17T00:30:00Z", event_id="manual",
                   collected="2026-12-17T09:40:00+09:00", available="2026-12-17T09:55:00+09:00")
        line = json.dumps(raw).encode()
        saved = news(line, "jsonl", archive=True)[0]
        self.assertEqual(saved["event_id"], "manual")
        self.assertEqual(saved["available"], raw["available"])
        live = news(line, "jsonl")[0]
        self.assertNotEqual(live["event_id"], "manual")
        self.assertEqual(live["collected"], NOW)
        self.assertEqual(live["available"], NOW)
        self.assertEqual(live["occurred"][11:16], "09:30")

    def test_atom_revision_and_fractional_second_never_backdated(self):
        blob = (b"<feed><entry><title>Item</title><id>id</id>"
                b"<published>2026-12-16T11:00:00Z</published>"
                b"<updated>2026-12-17T00:59:59.120Z</updated></entry></feed>")
        item, = news(blob, "atom")
        self.assertEqual(item["occurred"], NOW)

    def test_reject_unmapped_or_unsafe_payloads(self):
        invalid = [
            (b'{"id":"1","id":"2"}', "jsonl"), (b"[]", "json"), (b"{}", "json"),
            (b"<feed />", "rss"), (b"<!DOCTYPE rss><rss/>", "rss"),
            (b"<rss><channel><item /></channel></rss>", "rss"),
            (json.dumps([dict(BASE, symbol="000660")]).encode(), "json"),
            (json.dumps([dict(id="1", title="t", occurred=LATER)]).encode(), "json"),
            (json.dumps([dict(id="1", title="t", occurred=NOW[:-6])]).encode(), "json"),
            (b"a" * (MAX_BYTES + 1), "json"),
        ]
        for payload, fmt in invalid:
            with self.subTest(fmt=fmt), self.assertRaises((ParseError, ValueError)):
                news(payload, fmt)

    def test_stdin_and_new_output_file_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)/"records.json"
            args = [sys.executable, "-B", str(HERE/"feed_import.py"), "--file", "-", "--format", "json",
                    "--kind", "disclosure", "--source", "가상 공시", "--symbol", "005930",
                    "--captured", NOW, "--output", str(output)]
            blob = (HERE/"examples"/"disclosure.json").read_bytes()
            subprocess.run(args, input=blob, capture_output=True, check=True, timeout=8)
            before = output.read_bytes()
            self.assertEqual(json.loads(before)[0]["collected"], NOW)
            self.assertNotEqual(subprocess.run(args, input=blob, capture_output=True, timeout=8).returncode, 0)
            self.assertEqual(output.read_bytes(), before)

    def test_merged_files_retain_point_in_time_provenance(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = [Path(tmp)/"d.json", Path(tmp)/"n.json"]
            datasets = [example("disclosure.json", "json", "disclosure", NOW),
                        example("news.rss", "rss", "news", LATER)]
            for path, data in zip(paths, datasets):
                path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(ValueError):
                merge(paths, NOW)
            result = merge(paths, END)
            self.assertEqual(result, datasets[0]+datasets[1])
            self.assertEqual(collect(result, NOW)["duplicates"], 0)
            self.assertEqual(collect(result, LATER)["duplicates"], 1)


class StubbedPublicFeed(unittest.TestCase):
    @patch("public_feed._Connection")
    def test_urls_without_auth_or_query_only(self, connection):
        for url in ("http://feed.example/test", "https://localhost/rss", "https://user:pass@feed.example/",
                    "https://127.0.0.1/", "https://feed.example:444", "https://feed.example/path?key=abc",
                    "https://feed.example/#token", "https://feed.example/path\n"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                fetch(url)
        connection.assert_not_called()

    @patch("public_feed.socket.getaddrinfo")
    def test_mixed_dns_and_private_addresses_rejected(self, resolve):
        answer = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443))
        resolve.return_value = [answer]
        self.assertEqual(_public("feed.example"), answer)
        for local in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "224.0.0.1", "::1", "::ffff:127.0.0.1"):
            resolve.return_value = [answer, (*answer[:4], (local, 443))]
            with self.subTest(local=local), self.assertRaises(ValueError):
                _public("feed.example")

    @patch("public_feed._Connection")
    def test_single_get_no_redirect_no_compressed_or_large_response(self, connection):
        conn = connection.return_value
        response = MagicMock()
        conn.getresponse.return_value.__enter__.return_value = response
        for status, headers, value in [(302, {}, b"redirect"), (200, {"Content-Encoding": "gzip"}, b"data"),
                                      (200, {"Content-Length": str(MAX_BYTES+1)}, b"ignored"),
                                      (200, {"Content-Length": "20"}, b"short"),
                                      (200, {}, b"x"*(MAX_BYTES+1)), (200, {}, b"ok")]:
            response.status = status
            response.getheader.side_effect = headers.get
            response.read.return_value = value
            conn.reset_mock()
            if value == b"ok":
                self.assertEqual(fetch("https://feed.example/path"), value)
            else:
                with self.assertRaises(ValueError):
                    fetch("https://feed.example/path")
            conn.request.assert_called_once_with("GET", "/path",
                                                headers={"Connection": "close", "Accept-Encoding": "identity"})
