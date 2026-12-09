#!/bin/bash
# Run the PNG generator as N parallel watchdog'd shards (default 6). Each shard
# takes every Nth job of the catalog and has its own logs:
#   data/pngs/_run_shard<I>of<N>.log, data/pngs/_generation_log_shard<I>of<N>.jsonl
# Extra arguments are passed to the generator, e.g.:
#   ./run_parallel.sh 6 --catalog path/to/catalog.json
# Each job can use up to ~60 GB of RAM, so size N to the machine.

cd "$(dirname "$0")"
N=${1:-6}
shift
mkdir -p data/pngs
for ((I = 0; I < N; I++)); do
    DEFORMHUB_LOG="data/pngs/_run_shard${I}of${N}.log" \
        nohup ./watchdog.sh --shard "$I/$N" "$@" > /dev/null 2>&1 &
done
echo "started $N shards; follow with: tail -f data/pngs/_run_shard*of${N}.log"
