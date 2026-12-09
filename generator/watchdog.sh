#!/bin/bash
# Watchdog for generate_pngs_from_catalog.py: restarts it automatically if it
# dies unexpectedly (OOM-kill, crash, etc.), since the generator is resumable
# and safe to re-run. Stops once a full pass through the catalog completes
# cleanly (exit code 0), since remaining "FAILED" entries at that point are
# from real per-job errors (e.g. transient DNS blips), not a crash -- those
# get caught by re-running the generator once more by hand afterward.

cd "$(dirname "$0")"

PYTHON=${DEFORMHUB_PYTHON:-python}
LOG=${DEFORMHUB_LOG:-data/pngs/_run_full.log}
mkdir -p data/pngs

while true; do
    echo "===== $(date): watchdog starting generator =====" >> "$LOG"
    "$PYTHON" generate_pngs_from_catalog.py "$@" >> "$LOG" 2>&1
    EXIT_CODE=$?
    echo "===== $(date): generator exited with code $EXIT_CODE =====" >> "$LOG"

    if [ "$EXIT_CODE" -eq 0 ]; then
        echo "===== $(date): full pass completed cleanly, watchdog stopping =====" >> "$LOG"
        break
    fi

    echo "===== $(date): generator crashed, restarting in 10s =====" >> "$LOG"
    sleep 10
done
