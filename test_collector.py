"""collector.py 시험. 인터넷 없이 가짜 응답으로 중복·실패·재시도 동작을 확인한다.
실행: python -m unittest -v
"""
import io
import json
import os
import tempfile
import unittest
import urllib.error

import collector

SAMPLE = {
    "items": [
        {"id": {"videoId": "A1"}, "snippet": {"title": "영상1", "channelTitle": "c", "publishedAt": "2026-11-01T00:00:00Z"}},
        {"id": {"videoId": "A2"}, "snippet": {"title": "영상2", "channelTitle": "c", "publishedAt": "2026-11-02T00:00:00Z"}},
        {"id": {"videoId": "A3"}, "snippet": {"title": "영상3", "channelTitle": "c", "publishedAt": "2026-11-03T00:00:00Z"}},
    ]
}


def make_conn(testcase):
    path = tempfile.mktemp(suffix=".db")
    testcase.addCleanup(lambda: os.path.exists(path) and os.remove(path))
    conn = collector.open_db(path)
    testcase.addCleanup(conn.close)
    return conn


def count_rows(conn):
    return conn.execute("SELECT COUNT(*) FROM videos").fetchone()[0]


class CollectTests(unittest.TestCase):
    def test_first_run_saves_everything(self):
        conn = make_conn(self)
        stats = collector.run(["k"], conn, "KEY", fetcher=lambda *a: SAMPLE)
        self.assertEqual(stats, {"collected": 3, "duplicates": 0, "failed": 0})
        self.assertEqual(count_rows(conn), 3)

    def test_second_run_adds_nothing(self):
        conn = make_conn(self)
        collector.run(["k"], conn, "KEY", fetcher=lambda *a: SAMPLE)
        stats = collector.run(["k"], conn, "KEY", fetcher=lambda *a: SAMPLE)
        self.assertEqual(stats, {"collected": 0, "duplicates": 3, "failed": 0})
        self.assertEqual(count_rows(conn), 3)

    def test_only_new_items_are_added(self):
        conn = make_conn(self)
        collector.run(["k"], conn, "KEY", fetcher=lambda *a: SAMPLE)
        more = {"items": SAMPLE["items"] + [
            {"id": {"videoId": "A4"}, "snippet": {"title": "영상4"}}]}
        stats = collector.run(["k"], conn, "KEY", fetcher=lambda *a: more)
        self.assertEqual(stats, {"collected": 1, "duplicates": 3, "failed": 0})
        self.assertEqual(count_rows(conn), 4)

    def test_empty_result_is_logged(self):
        conn = make_conn(self)
        with self.assertLogs("collector", level="WARNING") as cm:
            stats = collector.run(["k"], conn, "KEY", fetcher=lambda *a: {"items": []})
        self.assertEqual(stats, {"collected": 0, "duplicates": 0, "failed": 0})
        self.assertTrue(any("빈 결과" in m for m in cm.output))

    def test_request_failure_is_counted_and_next_keyword_continues(self):
        conn = make_conn(self)
        def fetcher(kw, key, n):
            if kw == "bad":
                raise collector.FetchError("HTTP 403 quotaExceeded")
            return SAMPLE
        with self.assertLogs("collector", level="ERROR") as cm:
            stats = collector.run(["bad", "good"], conn, "KEY", fetcher=fetcher)
        self.assertEqual(stats, {"collected": 3, "duplicates": 0, "failed": 1})
        self.assertTrue(any("수집 실패" in m for m in cm.output))

    def test_malformed_item_is_counted_as_failed(self):
        conn = make_conn(self)
        data = {"items": SAMPLE["items"] + [{"id": {}, "snippet": {"title": "ID 없음"}}]}
        with self.assertLogs("collector", level="WARNING"):
            stats = collector.run(["k"], conn, "KEY", fetcher=lambda *a: data)
        self.assertEqual(stats, {"collected": 3, "duplicates": 0, "failed": 1})


class FetchTests(unittest.TestCase):
    def test_retries_then_raises(self):
        calls = []
        def opener(url, timeout):
            calls.append(1)
            raise urllib.error.URLError("network down")
        sleeps = []
        with self.assertLogs("collector", level="WARNING"):
            with self.assertRaises(collector.FetchError):
                collector.fetch_videos("k", "KEY", opener=opener, sleep=sleeps.append)
        self.assertEqual(len(calls), collector.MAX_RETRIES)
        self.assertEqual(sleeps, [2, 4])

    def test_does_not_retry_on_403(self):
        calls = []
        def opener(url, timeout):
            calls.append(1)
            body = io.BytesIO(json.dumps({"error": {"errors": [{"reason": "quotaExceeded"}]}}).encode())
            raise urllib.error.HTTPError(url, 403, "Forbidden", {}, body)
        with self.assertLogs("collector", level="WARNING"):
            with self.assertRaises(collector.FetchError) as cm:
                collector.fetch_videos("k", "KEY", opener=opener, sleep=lambda s: None)
        self.assertEqual(len(calls), 1)
        self.assertIn("quotaExceeded", str(cm.exception))

    def test_api_key_never_appears_in_logs_or_errors(self):
        def opener(url, timeout):
            raise urllib.error.URLError("network down")
        with self.assertLogs("collector", level="WARNING") as cm:
            with self.assertRaises(collector.FetchError) as err:
                collector.fetch_videos("k", "SECRETKEY123", opener=opener, sleep=lambda s: None)
        self.assertNotIn("SECRETKEY123", "\n".join(cm.output))
        self.assertNotIn("SECRETKEY123", str(err.exception))


if __name__ == "__main__":
    unittest.main()
