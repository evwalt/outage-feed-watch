"""Monitor the public power outage incident layer."""
import argparse
from contextlib import closing
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
import hashlib
import http.client
import json
import math
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener


QUERY_URL = (
    "https://services.arcgis.com/BLN4oKB0N1YSgvY8/arcgis/rest/services/"
    "Power_Outages_(View)/FeatureServer/0/query?"
    + urlencode({"where": "1=1", "outFields": "*", "f": "json"})
)
USER_AGENT = "outage-feed-watch/0.1"
UTILITY_FIELD = "UtilityCompany"
UTILITY = "SMUD"
CUSTOMERS_FIELD = "ImpactedCustomers"
REQUIRED_FIELDS = {"OBJECTID", UTILITY_FIELD, CUSTOMERS_FIELD}
MAX_BODY_BYTES = 8 * 1024 * 1024

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY,
    snapshot_key TEXT UNIQUE,
    polled_at TEXT NOT NULL,
    http_status INTEGER,
    latency_ms INTEGER NOT NULL,
    record_count INTEGER,
    outage_count INTEGER,
    customers_affected INTEGER,
    feed_timestamp TEXT,
    error TEXT
);
CREATE TABLE IF NOT EXISTS outages (
    snapshot_id INTEGER NOT NULL REFERENCES snapshots(id),
    object_id INTEGER NOT NULL,
    feature_json TEXT NOT NULL,
    PRIMARY KEY (snapshot_id, object_id)
);
CREATE TABLE IF NOT EXISTS polls (
    id INTEGER PRIMARY KEY,
    snapshot_id INTEGER NOT NULL REFERENCES snapshots(id),
    polled_at TEXT NOT NULL,
    latency_ms INTEGER NOT NULL
);
"""


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def utc_text(moment):
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def reject_constant(value):
    raise ValueError(f"invalid JSON constant {value}")


def parse_response(body, last_modified, now):
    data = json.loads(body, parse_constant=reject_constant)
    if not isinstance(data, dict):
        raise ValueError("expected an ArcGIS feature set object")
    if "error" in data:
        raise ValueError(f"ArcGIS error {data['error']!r}")
    if data.get("exceededTransferLimit", False) is not False:
        raise ValueError("ArcGIS response indicates a transfer limit")
    fields = data.get("fields")
    features = data.get("features")
    if not isinstance(features, list):
        raise ValueError("expected an ArcGIS features list")
    if features or "fields" in data:
        if not isinstance(fields, list):
            raise ValueError("expected an ArcGIS fields list")
        names = {
            field["name"] for field in fields
            if isinstance(field, dict) and isinstance(field.get("name"), str)
        }
        if not REQUIRED_FIELDS <= names:
            raise ValueError(f"missing fields: {', '.join(sorted(REQUIRED_FIELDS - names))}")

    records = []
    seen = set()
    for feature in features:
        attrs = feature.get("attributes") if isinstance(feature, dict) else None
        if not isinstance(attrs, dict) or not REQUIRED_FIELDS <= attrs.keys():
            raise ValueError("feature is missing required attributes")
        object_id = attrs["OBJECTID"]
        utility = attrs[UTILITY_FIELD]
        customers = attrs[CUSTOMERS_FIELD]
        if type(object_id) is not int or not 0 < object_id < 2**63 or object_id in seen:
            raise ValueError("invalid or duplicate OBJECTID")
        if not isinstance(utility, str) or not utility.strip():
            raise ValueError("invalid utility name")
        if customers is not None and (type(customers) is not int or not 0 <= customers < 2**31):
            raise ValueError("invalid impacted customer count")
        seen.add(object_id)
        if utility == UTILITY:
            records.append((object_id, customers, canonical_json(feature)))

    timestamp = None
    if last_modified is not None:
        try:
            updated = parsedate_to_datetime(last_modified)
        except (ValueError, OverflowError) as exc:
            raise ValueError("invalid Last-Modified timestamp") from exc
        if updated.tzinfo is None or updated > now:
            raise ValueError("Last-Modified timestamp is missing a zone or is in the future")
        timestamp = utc_text(updated)

    records.sort()
    counts = [customers for _, customers, _ in records]
    total_customers = None if None in counts else sum(counts)
    return len(features), records, total_customers, timestamp


def connect(path, *, readonly=False):
    if readonly:
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    else:
        db = sqlite3.connect(path, timeout=10)
    db.execute("PRAGMA foreign_keys = ON")
    return db


def poll(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(path)) as db:
        db.executescript(SCHEMA)
        return fetch_and_store(db)


def fetch_and_store(db):
    started = time.monotonic()
    latency = None
    status = None
    error = None
    record_count = customers = timestamp = outage_count = snapshot_key = None
    records = []
    polled_at = utc_text(datetime.now(UTC))
    request = Request(QUERY_URL, headers={"User-Agent": USER_AGENT})
    try:
        with build_opener(NoRedirects()).open(request, timeout=15) as response:
            status = response.status
            if status != 200:
                raise ValueError(f"expected HTTP 200, got {status}")
            body = response.read(MAX_BODY_BYTES + 1)
            modified = response.headers.get("Last-Modified")
        latency = round((time.monotonic() - started) * 1000)
        if len(body) > MAX_BODY_BYTES:
            raise ValueError("response exceeds size limit")
        record_count, records, customers, timestamp = parse_response(
            body, modified, datetime.now(UTC)
        )
        outage_count = len(records)
        if timestamp is not None:
            snapshot_key = f"time:{timestamp}"
        else:
            content = canonical_json([record_count, records])
            snapshot_key = "content:" + hashlib.sha256(content.encode()).hexdigest()
    except HTTPError as exc:
        status = exc.code
        exc.close()
        latency = round((time.monotonic() - started) * 1000)
        error = f"HTTP {status} {exc.reason}"
    except (OSError, http.client.HTTPException, ValueError, RecursionError) as exc:
        if latency is None:
            latency = round((time.monotonic() - started) * 1000)
        error = f"{type(exc).__name__}: {exc}"[:1000]

    with db:
        row = db.execute(
            """
            INSERT INTO snapshots (
                snapshot_key, polled_at, http_status, latency_ms, record_count,
                outage_count, customers_affected, feed_timestamp, error
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(snapshot_key) DO NOTHING RETURNING id
            """,
            (snapshot_key, polled_at, status, latency, record_count,
             outage_count, customers, timestamp, error),
        ).fetchone()
        if row is not None:
            snapshot_id = row[0]
            db.executemany(
                "INSERT INTO outages VALUES (?, ?, ?)",
                [(snapshot_id, object_id, feature) for object_id, _, feature in records],
            )
        else:
            snapshot_id = db.execute(
                "SELECT id FROM snapshots WHERE snapshot_key = ?", (snapshot_key,)
            ).fetchone()[0]
        db.execute(
            "INSERT INTO polls (snapshot_id, polled_at, latency_ms) VALUES (?, ?, ?)",
            (snapshot_id, polled_at, latency),
        )

    label = f"{polled_at} | HTTP {status if status is not None else 'n/a'} | {latency} ms"
    if error is not None:
        print(f"{label} | poll failed | {' '.join(error.split())}")
        return 1
    disposition = "stored" if row is not None else "reused"
    print(f"{label} | {record_count} statewide | {outage_count} {UTILITY} outages"
          f" | {customers if customers is not None else 'unknown'} affected"
          f" | feed {timestamp or 'unknown'} | snapshot {snapshot_id} {disposition}")
    return 0


def percentile(sorted_values, fraction):
    if not sorted_values:
        return "n/a"
    index = math.ceil(len(sorted_values) * fraction) - 1
    return f"{sorted_values[index]} ms"


def report(path, alerts_log, availability_target, stale_minutes, *, now=None):
    now = now or datetime.now(UTC)
    polls = []
    trend = []
    timestamp = None
    if path.exists():
        with closing(connect(path, readonly=True)) as db:
            db.execute("BEGIN")
            polls = db.execute(
                """
                SELECT p.latency_ms, s.error
                FROM polls AS p JOIN snapshots AS s ON p.snapshot_id = s.id
                """
            ).fetchall()
            timestamp = db.execute("SELECT MAX(feed_timestamp) FROM snapshots").fetchone()[0]
            trend = db.execute(
                """
                SELECT COALESCE(s.feed_timestamp, MAX(p.polled_at), s.polled_at) AS observed,
                       s.outage_count, s.customers_affected, s.feed_timestamp IS NOT NULL
                FROM snapshots AS s LEFT JOIN polls AS p ON p.snapshot_id = s.id
                WHERE s.error IS NULL
                GROUP BY s.id
                ORDER BY observed DESC, s.id DESC LIMIT 5
                """
            ).fetchall()

    successful = sum(error is None for _, error in polls)
    availability = 100 * successful / len(polls) if polls else None
    age = (now - datetime.fromisoformat(timestamp)).total_seconds() / 60 if timestamp else None
    availability_text = f"{availability:.2f}% ({successful}/{len(polls)})" if polls else "n/a (0/0)"
    age_text = f"{age:.1f} min ({timestamp})" if age is not None else "unknown"
    latencies = sorted(latency for latency, error in polls if error is None)

    print(f"{'Metric':<24} {'Value':<43} Target")
    print(f"{'Availability':<24} {availability_text:<43} >= {availability_target:g}%")
    print(f"{'Feed age':<24} {age_text:<43} <= {stale_minutes:g} min")
    print(f"{'Successful latency p50':<24} {percentile(latencies, 0.50)}")
    print(f"{'Successful latency p95':<24} {percentile(latencies, 0.95)}")
    print(f"\n{UTILITY} outage trend (up to five snapshots, oldest first)")
    print(f"{'Timestamp (UTC)':<26} {'Outages':>8} {'Affected':>10}  Clock")
    if not trend:
        print("No successful snapshots")
    for observed, count, customers, timed in reversed(trend):
        affected = customers if customers is not None else "unknown"
        print(f"{observed:<26} {count:>8} {affected:>10}  {'feed' if timed else 'poll'}")

    breaches = []
    if availability is None or availability < availability_target:
        breaches.append(f"availability {availability_text} below target {availability_target:g}%"
                        if polls else "availability unknown (no polls)")
    if age is None:
        breaches.append("freshness unknown (no feed timestamp)")
    elif age > stale_minutes:
        breaches.append(f"feed age {age:.1f} min exceeds {stale_minutes:g} min")
    elif age < 0:
        breaches.append("feed timestamp is in the future")
    if breaches:
        line = f"{utc_text(now)} ALERT | " + " | ".join(breaches)
        print(line)
        alerts_log.parent.mkdir(parents=True, exist_ok=True)
        with alerts_log.open("a", encoding="utf-8") as log:
            log.write(line + "\n")
        return 1
    return 0


def database_fingerprint(db):
    counts = []
    digest = hashlib.sha256()
    for table, order in (("snapshots", "id"), ("outages", "snapshot_id, object_id"),
                         ("polls", "id")):
        digest.update(table.encode() + b"\n")
        count = 0
        for row in db.execute(f"SELECT * FROM {table} ORDER BY {order}"):
            digest.update(canonical_json(row).encode() + b"\n")
            count += 1
        counts.append(count)
    return tuple(counts), digest.hexdigest()


def copy_database(source, destination):
    with closing(connect(source, readonly=True)) as original:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
            staged = Path(directory) / "copy.db"
            with closing(connect(staged)) as copy:
                original.backup(copy, pages=128)
                if copy.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise ValueError("SQLite integrity check failed on copy")
                database_fingerprint(copy)
            destination.hardlink_to(staged)
    print(f"Copied {source} to {destination}")
    return 0


def verify_restore(source, restored):
    if restored.exists() and source.samefile(restored):
        raise ValueError("source and restored databases must be different files")
    fingerprints = []
    for label, path in (("Source", source), ("Restored", restored)):
        with closing(connect(path, readonly=True)) as db:
            db.execute("BEGIN")
            counts, checksum = database_fingerprint(db)
        fingerprints.append((counts, checksum))
        print(f"{label:<8} | {counts[0]} snapshots | {counts[1]} outages | {counts[2]} polls"
              f" | data SHA-256 {checksum}")
    match = fingerprints[0] == fingerprints[1]
    print("Restore verified" if match else "Restore verification failed")
    return 0 if match else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("data/outages.db"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("poll", help="fetch the incident layer once")
    health = commands.add_parser("report", help="report health and log any breach")
    health.add_argument("--availability-target", type=float, default=99, metavar="PERCENT")
    health.add_argument("--stale-minutes", type=float, default=45, metavar="MINUTES")
    health.add_argument("--alerts-log", type=Path, default=Path("data/alerts.log"))
    backup = commands.add_parser("backup", help="make a timestamped online backup")
    backup.add_argument("--directory", type=Path, default=Path("backups"))
    restore = commands.add_parser("restore", help="copy a backup into a fresh --db path")
    restore.add_argument("backup", type=Path)
    verify = commands.add_parser("verify-restore", help="compare --db with a restored copy")
    verify.add_argument("restored", type=Path)
    args = parser.parse_args(argv)

    try:
        match args.command:
            case "poll":
                return poll(args.db)
            case "report":
                if not 0 <= args.availability_target <= 100:
                    health.error("--availability-target must be between 0 and 100")
                if not math.isfinite(args.stale_minutes) or args.stale_minutes <= 0:
                    health.error("--stale-minutes must be finite and positive")
                return report(args.db, args.alerts_log, args.availability_target, args.stale_minutes)
            case "backup":
                stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
                return copy_database(args.db, args.directory / f"outages-{stamp}.db")
            case "restore":
                return copy_database(args.backup, args.db)
            case "verify-restore":
                return verify_restore(args.db, args.restored)
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"{args.command} error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
