#!/bin/sh
set -eu
cd "$(dirname "$0")/.."

python=${PYTHON_BIN:-python3}
poll_status=0
"$python" outage_feed_watch.py poll || poll_status=$?
report_status=0
"$python" outage_feed_watch.py report "$@" || report_status=$?

if [ "$report_status" -gt "$poll_status" ]; then
    exit "$report_status"
fi
exit "$poll_status"
