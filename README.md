# Outage Feed Watch

Outage Feed Watch monitors California's public power outage feed for Sacramento Municipal Utility District (SMUD) incidents. It records each poll, checks availability and freshness against service-level targets, and provides a verified database recovery workflow.

## Overview

The California Office of Emergency Services (Cal OES) publishes a statewide incident layer that is refreshed about every 15 minutes and shows current outages. The job queries that layer once per run, records the statewide feature count, and stores the SMUD incidents and affected customer count in SQLite. The retained snapshots show how outages change over time. [California Open Data catalog](https://publish.data.ca.gov/dataset/statewide-power-outages-public-view)

## Architecture

```text
ArcGIS incident layer → poll → SQLite → report → alerts log and exit status
                                  │
                                  └── online backup → restore → verify-restore
```

`scripts/run_poll.sh` runs the report after every poll, including failed polls. The examples in `deploy/` schedule the job every 15 minutes with cron or launchd.

## Design Decisions

- **One request per poll.** The statewide [incident query](https://services.arcgis.com/BLN4oKB0N1YSgvY8/arcgis/rest/services/Power_Outages_%28View%29/FeatureServer/0/query?where=1%3D1&outFields=%2A&f=json) supplies the total count and the features that match `UtilityCompany = SMUD`. The job validates the response and records transport or data errors. Any missing `ImpactedCustomers` value among matching incidents makes the total unknown.
- **Freshness follows the response.** The query schema has incident dates and no feed update field. The report uses the HTTP `Last-Modified` header as the age of the served representation. The header can reflect ArcGIS caching, so it cannot establish when SMUD last published data. Missing timestamps stay unknown. The separately cataloged provider status dataset covers Maryland utilities. [Maryland provider status catalog](https://catalog.data.gov/dataset/power-outages-provider-feed-status)
- **Every poll counts.** Each attempt contributes to availability, including failures and successful repeats. Successful polls sharing a feed timestamp reuse one snapshot and one set of outage rows. Without a timestamp, equivalent monitored content reuses one snapshot. Latency percentiles use the nearest rank among successful polls.
- **Recovery is verifiable.** Backups use SQLite's online backup API. Restore requires a fresh path, and verification compares table counts and a SHA-256 checksum covering snapshots, outages, and polls.

## Getting Started

### Prerequisites

Use Python 3.13.7, pinned in `.python-version`, with the bundled SQLite module. Run commands from the repository root. The runtime and tests use the Python standard library.

### Run

```sh
./scripts/dev_up.sh
python3 outage_feed_watch.py report
./scripts/run_poll.sh --availability-target 99 --stale-minutes 45
python3 outage_feed_watch.py backup
```

`dev_up.sh` creates the local database and runs one poll. `dev_down.sh` deletes the local `data/` and `backups/` directories. See the [operations runbook](docs/runbook.md) for command usage, scheduling, alert interpretation, and recovery.

### Test

```sh
python3 -m unittest
```

Tests use a recorded ArcGIS response and simulated failures. They run offline.

## Results

The December 11, 2026 live run recorded 100% availability across three polls. The feed contained three SMUD incidents affecting five customers. Repeated polls reused the same snapshot, and the restored copy matched the source. [Live Results](docs/results.md)

## Roadmap

- Evaluate a utility-level heartbeat for upstream freshness.
- Define snapshot retention and a backup rotation schedule.

## Repository Structure

| Path | Contents |
| --- | --- |
| `outage_feed_watch.py` | Polling, SQLite storage, reporting, backup, and recovery |
| `scripts/` | Scheduled job and local setup and teardown |
| `deploy/` | Cron and launchd examples |
| `tests/` | Offline tests and recorded ArcGIS fixture |
| `docs/` | Operations runbook and live verification results |
