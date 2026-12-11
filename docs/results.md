# Live Results

December 11, 2026, 1249 to 1250 PST. The run used a local Intel Mac with macOS 13.7.8, Python 3.13.7, and SQLite 3.50.4. Command output timestamps use Coordinated Universal Time (UTC).

## Source Check

The supplied federal statewide catalog URL returned HTTP 404. The California Open Data catalog linked to the public ArcGIS service and its Power Outage Incidents layer. The query returned `UtilityCompany` and `ImpactedCustomers`. It returned `StartDate` and `EstimatedRestoreDate` at the incident level. The monitor used the query response's HTTP `Last-Modified` header for representation freshness. The unmodified `tests/fixtures/incidents.json` was captured from the live layer during discovery on the same date. [California Open Data catalog](https://publish.data.ca.gov/dataset/statewide-power-outages-public-view)

The provider status catalog entry linked to a Maryland Socrata dataset. The distinct `prov_style` values contained no SMUD entry, so the job uses only the California incident layer. [Maryland provider status catalog](https://catalog.data.gov/dataset/power-outages-provider-feed-status)

## Live Polls and Recovery

Three live polls completed about four to five seconds apart. The first stored a snapshot and the next two reused it. The default targets passed. The restored copy matched the live database on all row counts and the checksum for snapshots, outages, and polls.

```text
$ python3 outage_feed_watch.py poll
2026-12-11T20:49:29.851Z | HTTP 200 | 455 ms | 204 statewide | 3 SMUD outages | 5 affected | feed 2026-12-11T20:44:17.000Z | snapshot 1 stored
Exit status: 0
$ python3 outage_feed_watch.py poll
2026-12-11T20:49:34.428Z | HTTP 200 | 402 ms | 204 statewide | 3 SMUD outages | 5 affected | feed 2026-12-11T20:44:17.000Z | snapshot 1 reused
Exit status: 0
$ python3 outage_feed_watch.py poll
2026-12-11T20:49:38.961Z | HTTP 200 | 134 ms | 204 statewide | 3 SMUD outages | 5 affected | feed 2026-12-11T20:44:17.000Z | snapshot 1 reused
Exit status: 0
$ python3 outage_feed_watch.py report
Metric                   Value                                       Target
Availability             100.00% (3/3)                               >= 99%
Feed age                 5.4 min (2026-12-11T20:44:17.000Z)          <= 45 min
Successful latency p50   402 ms
Successful latency p95   455 ms

SMUD outage trend (up to five snapshots, oldest first)
Timestamp (UTC)             Outages   Affected  Clock
2026-12-11T20:44:17.000Z          3          5  feed
Exit status: 0
$ python3 outage_feed_watch.py backup
Copied data/outages.db to backups/outages-20261211T204939.366223Z.db
Exit status: 0
$ python3 outage_feed_watch.py --db data/restored.db restore backups/outages-20261211T204939.366223Z.db
Copied backups/outages-20261211T204939.366223Z.db to data/restored.db
Exit status: 0
$ python3 outage_feed_watch.py verify-restore data/restored.db
Source   | 1 snapshots | 3 outages | 3 polls | data SHA-256 ae4d0f48c5dcefcfb3d8fd7c920c9a5c3cea138dd3b8957abf4610550c7ece96
Restored | 1 snapshots | 3 outages | 3 polls | data SHA-256 ae4d0f48c5dcefcfb3d8fd7c920c9a5c3cea138dd3b8957abf4610550c7ece96
Restore verified
Exit status: 0
```

## Alert Drill

The report read the same database with a deliberately low staleness threshold and wrote the alert to a separate drill log.

```text
$ python3 outage_feed_watch.py report --stale-minutes 0.01 --alerts-log data/drill-alerts.log
Metric                   Value                                       Target
Availability             100.00% (3/3)                               >= 99%
Feed age                 6.5 min (2026-12-11T20:44:17.000Z)          <= 0.01 min
Successful latency p50   402 ms
Successful latency p95   455 ms

SMUD outage trend (up to five snapshots, oldest first)
Timestamp (UTC)             Outages   Affected  Clock
2026-12-11T20:44:17.000Z          3          5  feed
2026-12-11T20:50:45.133Z ALERT | feed age 6.5 min exceeds 0.01 min
Exit status: 1
$ cat data/drill-alerts.log
2026-12-11T20:50:45.133Z ALERT | feed age 6.5 min exceeds 0.01 min
```

## Offline Verification

`python3 -m unittest` returned `OK` with exit status 0. The launchd property list passed `plutil -lint`, and all shell scripts passed `sh -n`. An offline shell smoke test confirmed setup, reporting after a failed poll, exit status propagation, and teardown. The scheduler examples were left inactive.
