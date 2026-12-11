from contextlib import closing, redirect_stdout
from datetime import UTC, datetime
from io import BytesIO, StringIO
from pathlib import Path
from socket import gaierror
from tempfile import TemporaryDirectory
import json
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

import outage_feed_watch as watch


FIXTURE = (Path(__file__).parent / "fixtures" / "incidents.json").read_bytes()
MODIFIED = "Fri, 11 Dec 2026 20:44:17 GMT"
TIMESTAMP = "2026-12-11T20:44:17.000Z"
NOW = datetime(2026, 12, 11, 22, tzinfo=UTC)


class WatchTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.db = Path(directory) / "live.db"
        self.log = Path(directory) / "alerts.log"
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.opener = self.enterContext(patch.object(watch, "build_opener")).return_value
        self.opener.open.side_effect = AssertionError("test must supply a recorded response")

    def serve(self, body=FIXTURE, last_modified=MODIFIED):
        response = Mock(status=200, headers={"Last-Modified": last_modified})
        response.read.return_value = body
        self.opener.open.side_effect = None
        self.opener.open.return_value.__enter__.return_value = response

    def poll(self, now=NOW):
        with patch.object(watch, "datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            return watch.poll(self.db)

    def query(self, sql):
        with closing(watch.connect(self.db, readonly=True)) as db:
            return db.execute(sql).fetchall()

    def test_parse_recorded_response(self):
        count, records, customers, timestamp = watch.parse_response(FIXTURE, MODIFIED, NOW)
        self.assertEqual((count, len(records), customers, timestamp), (204, 3, 5, TIMESTAMP))
        for _, _, feature in records:
            self.assertEqual(json.loads(feature)["attributes"]["UtilityCompany"], "SMUD")

    def test_malformed_response_is_recorded(self):
        for body in (b"{", b'{"fields":[],"features":[]}', b'{"error":{"code":500}}'):
            with self.subTest(body=body):
                self.serve(body)
                self.assertEqual(self.poll(), 1)
        snapshots = self.query("SELECT http_status, error FROM snapshots")
        self.assertEqual([status for status, _ in snapshots], [200, 200, 200])
        self.assertTrue(all(error for _, error in snapshots))
        self.assertEqual(self.query("SELECT COUNT(*) FROM outages"), [(0,)])

    def test_rejects_invalid_or_future_timestamp(self):
        for timestamp in ("bad timestamp", "Fri, 11 Dec 2026 23:00:00 GMT"):
            with self.subTest(timestamp=timestamp):
                with self.assertRaisesRegex(ValueError, "Last-Modified"):
                    watch.parse_response(FIXTURE, timestamp, NOW)

    def test_http_failure_is_recorded_and_counts_against_availability(self):
        self.serve()
        self.assertEqual(self.poll(), 0)
        self.opener.open.side_effect = HTTPError(
            watch.QUERY_URL, 503, "Service Unavailable", {}, BytesIO()
        )
        self.assertEqual(self.poll(), 1)
        self.assertEqual(
            self.query("SELECT http_status, error FROM snapshots WHERE error IS NOT NULL"),
            [(503, "HTTP 503 Service Unavailable")],
        )
        self.assertEqual(watch.report(self.db, self.log, 99, 90, now=NOW), 1)
        self.assertIn("availability 50.00% (1/2)", self.log.read_text())

    def test_transport_failures_are_recorded_and_count_against_availability(self):
        self.serve()
        self.assertEqual(self.poll(), 0)
        for error in (URLError(gaierror("name resolution failed")), TimeoutError("timed out")):
            with self.subTest(error=type(error).__name__):
                self.opener.open.side_effect = error
                with patch.object(watch.time, "monotonic", side_effect=[10, 10.125]):
                    self.assertEqual(self.poll(), 1)
        self.assertEqual(
            self.query(
                "SELECT s.http_status, s.latency_ms, p.latency_ms, s.error "
                "FROM polls AS p JOIN snapshots AS s ON s.id = p.snapshot_id "
                "WHERE s.error IS NOT NULL ORDER BY p.id"
            ),
            [(None, 125, 125, "URLError: <urlopen error name resolution failed>"),
             (None, 125, 125, "TimeoutError: timed out")],
        )
        self.assertEqual(watch.report(self.db, self.log, 99, 90, now=NOW), 1)
        self.assertIn("availability 33.33% (1/3)", self.log.read_text())

    def test_stale_feed_triggers_alert(self):
        self.serve()
        self.assertEqual(self.poll(), 0)
        self.assertEqual(watch.report(self.db, self.log, 99, 45, now=NOW), 1)
        line = self.log.read_text()
        self.assertIn("ALERT | feed age 75.7 min exceeds 45 min", line)
        self.assertEqual(len(line.splitlines()), 1)
        self.assertIn(line.strip(), self.output.getvalue())
        self.assertEqual(watch.report(self.db, self.log, 99, 90, now=NOW), 0)

    def test_idempotent_snapshot_keeps_every_poll(self):
        self.serve()
        self.assertEqual(self.poll(), 0)
        self.assertEqual(self.poll(), 0)
        self.assertEqual(self.query("SELECT COUNT(*) FROM snapshots"), [(1,)])
        self.assertEqual(self.query("SELECT COUNT(*) FROM outages"), [(3,)])
        self.assertEqual(self.query("SELECT COUNT(*) FROM polls"), [(2,)])
        self.assertEqual(watch.report(self.db, self.log, 99, 90, now=NOW), 0)
        self.assertIn("100.00% (2/2)", self.output.getvalue())
        self.assertEqual(self.opener.open.call_count, 2)
        request = self.opener.open.call_args.args[0]
        self.assertEqual(request.full_url, watch.QUERY_URL)
        self.assertEqual(request.get_header("User-agent"), "outage-feed-watch/0.1")
        self.assertEqual(self.opener.open.call_args.kwargs, {"timeout": 15})

    def test_empty_feed_and_missing_timestamp(self):
        body = json.loads(FIXTURE)
        body["features"] = []
        self.serve(json.dumps(body).encode(), last_modified=None)
        self.assertEqual(self.poll(), 0)
        self.assertEqual(self.poll(), 0)
        self.assertEqual(
            self.query("SELECT record_count, outage_count, customers_affected, feed_timestamp "
                       "FROM snapshots"),
            [(0, 0, 0, None)],
        )
        self.assertEqual(watch.report(self.db, self.log, 99, 45, now=NOW), 1)
        self.assertIn("freshness unknown", self.log.read_text())

    def test_empty_feed_without_fields(self):
        self.serve(b'{"features":[]}')
        self.assertEqual(self.poll(), 0)
        self.assertEqual(
            self.query("SELECT record_count, outage_count, customers_affected, feed_timestamp "
                       "FROM snapshots"),
            [(0, 0, 0, TIMESTAMP)],
        )

    def test_untimestamped_trend_uses_latest_linked_poll(self):
        self.serve(last_modified=None)
        self.assertEqual(self.poll(NOW.replace(minute=1)), 0)
        empty = json.loads(FIXTURE)
        empty["features"] = []
        self.serve(json.dumps(empty).encode(), last_modified=None)
        self.assertEqual(self.poll(NOW.replace(minute=2)), 0)
        self.serve(last_modified=None)
        self.assertEqual(self.poll(NOW.replace(minute=3)), 0)

        watch.report(self.db, self.log, 99, 45, now=NOW.replace(minute=4))
        rows = [line.split() for line in self.output.getvalue().splitlines()
                if line.endswith(" poll")]
        self.assertEqual(rows, [
            ["2026-12-11T22:02:00.000Z", "0", "0", "poll"],
            ["2026-12-11T22:03:00.000Z", "3", "5", "poll"],
        ])

    def test_backup_restore_verification(self):
        self.serve()
        self.assertEqual(self.poll(), 0)
        directory = self.db.parent / "backups"
        restored = self.db.with_name("restored.db")
        self.assertEqual(watch.main(["--db", str(self.db), "backup", "--directory", str(directory)]), 0)
        backup, = directory.glob("outages-*.db")
        self.assertEqual(watch.main(["--db", str(restored), "restore", str(backup)]), 0)
        self.assertEqual(watch.verify_restore(self.db, restored), 0)
        with self.assertRaises(FileExistsError):
            watch.copy_database(backup, restored)
        with closing(watch.connect(restored)) as db, db:
            db.execute("UPDATE snapshots SET customers_affected = 42")
        self.assertEqual(watch.verify_restore(self.db, restored), 1)

    def test_restore_verification_detects_outage_and_poll_changes(self):
        self.serve()
        self.assertEqual(self.poll(), 0)
        for table, update in (
            ("outages", "UPDATE outages SET feature_json = '{}'"),
            ("polls", "UPDATE polls SET latency_ms = latency_ms + 1"),
        ):
            with self.subTest(table=table):
                restored = self.db.with_name(f"{table}.db")
                self.assertEqual(watch.copy_database(self.db, restored), 0)
                with closing(watch.connect(restored)) as db, db:
                    db.execute(update)
                self.assertEqual(watch.verify_restore(self.db, restored), 1)


if __name__ == "__main__":
    unittest.main()
