# Operations Runbook

## Job Overview

Every 15 minutes, the job makes one request to the Power Outage Incidents layer, validates the response, records the attempt, and stores the Sacramento Municipal Utility District (SMUD) features. A repeat with the same timestamp reuses its successful snapshot. The report runs even if the poll fails. The job writes one line to `data/alerts.log` for each report that breaches a target or has insufficient health data.

The incident query returns `UtilityCompany`, `ImpactedCustomers`, and incident timestamps such as `StartDate`. Feed freshness uses the query response's HTTP `Last-Modified` header as a proxy for representation age. The layer metadata has a separate edit timestamp, and ArcGIS can serve a cached query response. [Power Outage Incidents layer](https://services.arcgis.com/BLN4oKB0N1YSgvY8/arcgis/rest/services/Power_Outages_%28View%29/FeatureServer/0)

## Schedule the Job

From the checkout, run `mkdir -p data`. Choose one scheduler. In the example, replace the checkout and interpreter placeholders with absolute paths to the checkout and Python 3.13.7.

- **Cron.** Add the line from `deploy/crontab.example` with `crontab -e`. Job output goes to `data/cron.log`.
- **macOS launchd.** Copy the edited `deploy/com.outage-feed-watch.poll.plist` to `~/Library/LaunchAgents/`. Run `plutil -lint ~/Library/LaunchAgents/com.outage-feed-watch.poll.plist` and `launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.outage-feed-watch.poll.plist`. Check `launchctl print "gui/$(id -u)/com.outage-feed-watch.poll"` and the files `data/launchd.log` and `data/launchd-error.log`.

## Check Health

Run both commands from the checkout.

```sh
python3 outage_feed_watch.py report
tail -n 20 data/alerts.log
```

The alert log is created on the first breach. The report shows availability across retained attempts, the age of the newest known feed timestamp, successful-request latency percentiles, and up to five distinct SMUD snapshots in time order. A valid response with zero SMUD incidents is a successful poll. An alert can persist after the feed recovers if prior failures still put retained availability below target.

The defaults are 99% availability and a maximum feed age of 45 minutes. Set `--availability-target PERCENT` and `--stale-minutes MINUTES` on `report` or pass them to `scripts/run_poll.sh`. A report exits with status 0 when targets pass, 1 on breach, and 2 on an operational error such as an unreadable database. A poll exits with status 1 when the request or payload fails and status 2 when the tool cannot record the result. The wrapper returns the higher status.

## Respond to Feed Problems

### Feed Down

Check the scheduler output for the poll time, status, latency, and error. If the job has stopped producing output, check its configuration and the checkout and log permissions. If the job is running but reports transport errors, check network connectivity, name resolution, and TLS on the job host. For repeated HTTP errors, capture the status and times and escalate. Let the scheduled interval govern retries.

### Stale or Missing Timestamp

Check the host clock, the newest timestamp in the report, and provider status at the next scheduled poll. Compare the query's HTTP `Last-Modified` with the layer metadata's `editingInfo.dataLastEditDate` if you need to distinguish cached output from an aging source layer. Keep the last successful snapshot available for reference. If the timestamp stays stale or missing across scheduled polls, escalate with the latest successful response time and the reported age.

### Malformed Response

Read the specific validation error in the job output. ArcGIS can return an error object with HTTP 200. Missing required attributes, an invalid `Last-Modified` header, or a transfer-limit response also fail validation. Compare a saved response with `tests/fixtures/incidents.json` and the layer schema. If the publisher changed the contract, update the parser and add a regression case before deployment.

## Escalate to the Data Provider

Contact the California Office of Emergency Services (Cal OES) geographic information systems (GIS) team at `gissupport@caloes.ca.gov`. Include the incident query URL, the affected utility, UTC poll times, HTTP status, the last known feed timestamp, and the exact error or a representative response excerpt. [California Open Data catalog contact](https://publish.data.ca.gov/dataset/statewide-power-outages-public-view)

## Back Up and Restore

Create an online backup. Use the path printed by `backup` in place of the example filename.

```sh
python3 outage_feed_watch.py backup
python3 outage_feed_watch.py --db data/restored.db restore backups/outages-YYYYMMDDTHHMMSS.ffffffZ.db
python3 outage_feed_watch.py --db backups/outages-YYYYMMDDTHHMMSS.ffffffZ.db verify-restore data/restored.db
python3 outage_feed_watch.py --db data/restored.db report --alerts-log data/restore-drill-alerts.log
```

`backup` writes a UTC-timestamped copy under `backups/` by default. `restore` refuses an existing destination. `verify-restore` compares poll, snapshot, and outage row counts and a checksum covering all three tables. Compare with the backup for recovery after the live database has advanced. The report on the restored copy can breach the freshness target if the backup is old.

To put the restored copy into service, stop the scheduler and wait for any active poll to finish. Move the affected database and any SQLite sidecar files out of the way and retain them for diagnosis. Restore the verified backup into the fresh `data/outages.db` path, and then verify that path against the backup. Restart the scheduler and check the next poll and report.

## Patch and Deploy

The interpreter version is pinned to Python 3.13.7 in `.python-version`. Keep the scheduler's `PYTHON_BIN` on that release. For an interpreter upgrade, update the pin and scheduler path together.

Back up the live database before deploying a patch. Run `python3 -m unittest` with the pinned interpreter before deploying. Check the report and verify a test restore when a patch touches storage. Pause the scheduler during deployment, resume it after the changes are in place, and check the first scheduled run. If the patch fails, return to the previous code and interpreter. If database compatibility also changed, use the verified pre-deployment backup.
