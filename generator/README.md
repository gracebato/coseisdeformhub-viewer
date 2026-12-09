# PNG generator

Renders the images the viewer shows for every dataset in `../catalog.json`:
`los.png`, `wrapped.png`, `wrapped_overlay.png` (the map overlay), `range.png`,
`azimuth.png`, plus a `metadata.json` (bounds, stats, color limits). Output goes to
`data/pngs/<event_id>/<dataset_id>/`, which is then synced to the S3 folder the
viewer loads images from (`imageBaseUrl` in `assets/coseisdeformhub_viewer.html`).

## Setup

Install [pixi](https://pixi.sh), then from this folder:

```bash
pixi install
```

## Point it at the .nc files

Each dataset's `url` in `catalog.json` is an aria-share URL. If the
`HISTORIC_EVENTS` tree is on a local disk, pass that directory and the files are
read in place (the part of the URL after `/HISTORIC_EVENTS/` is appended to it):

```bash
export DEFORMHUB_NC_ROOT=/path/to/HISTORIC_EVENTS   # or --local-root
```

Files missing locally are skipped (logged as failed), not downloaded, to avoid
S3 egress. Only with `--allow-download` is the 3-4 GB `.nc` fetched into
`data/cache/` and deleted after rendering. Keep the local path out of git:
set it in your shell, not in a tracked file.

## Run

Try one event first and look at the PNGs:

```bash
pixi run python generate_pngs_from_catalog.py --event-id ci38457511
```

Full run (resumable: finished datasets are skipped; the watchdog restarts the
generator if it crashes and stops after one clean pass). One dataset takes ~4-5
minutes and can use ~60 GB of RAM for large frames.

```bash
DEFORMHUB_PYTHON="$(pixi run which python)" nohup ./watchdog.sh > /dev/null 2>&1 &
tail -f data/pngs/_run_full.log
```

Or split it across N parallel processes (each takes every Nth dataset and has
its own logs, `data/pngs/_run_shard<I>of<N>.log`); size N to the machine's RAM:

```bash
DEFORMHUB_PYTHON="$(pixi run which python)" ./run_parallel.sh 6
tail -f data/pngs/_run_shard*of6.log
```

Useful options: `--event-id ID` (repeatable), `--shard I/N`, `--only-job-id DATASET_ID`,
`--start N` / `--limit N`, `--catalog PATH`.

Afterwards:
- `grep -c "not found locally" data/pngs/_run_*.log` should be 0 when
  `DEFORMHUB_NC_ROOT` is set.
- Failures: `grep '"status": "error"' data/pngs/_generation_log*.jsonl`; run the
  generator again to retry them.

## Upload

Needs AWS credentials with write access to the bucket:

```bash
pixi run python sync_to_s3.py --bucket <bucket> --profile <profile> --dry-run
pixi run python sync_to_s3.py --bucket <bucket> --profile <profile>
```

Log files (`_*`) are never uploaded; they contain local paths.

Files are uploaded with `Cache-Control: max-age=3600`, so browsers pick up
regenerated PNGs within an hour. To make everyone see them right away, bump
`imageVersion` in `../assets/coseisdeformhub_viewer.html` in the same PR that
updates `../metadata/`; it changes every PNG URL (`?v=<n>`), so no cached copy
is reused.

Files uploaded before the cache-control flag was added have no such header. To
set it on them once without re-uploading:

```bash
aws s3 cp s3://<bucket>/COSEIS-ONE_STOP_SHOP/deformhub-viewer/pngs/ \
  s3://<bucket>/COSEIS-ONE_STOP_SHOP/deformhub-viewer/pngs/ --recursive \
  --metadata-directive REPLACE --cache-control max-age=3600 \
  --exclude '*' --include '*.png' --content-type image/png --profile <profile>
```

## Conventions baked into the PNGs

- **LOS displacement and range offsets:** positive = ground motion toward the
  satellite. Raw values from the `.nc`.
- **Azimuth offsets:** positive = ground motion along the satellite's flight
  direction. The raw `azimuthPixelOffsets` in the `.nc` are positive *opposite*
  to the flight direction on both ascending and descending tracks (checked on
  Ridgecrest 2019 against its known right-lateral slip), so the generator negates
  them for every orbit.
- **Offset color scales:** each offset map gets its own symmetric scale at the
  98th percentile of |offset|, but never narrower than 3 quantization steps
  (~0.66 m azimuth). LOS uses the 2-98th percentile.
- **Map overlay:** `wrapped_overlay.png` is resampled so its rows are evenly
  spaced in Web Mercator, so it lands in the right place when pinned to the
  lat/lon bounds in `metadata.json`.

## Housekeeping

- `excluded_jobs.json` lists datasets never to (re)generate, with the reason.
- `PNG_VERSION` in `generate_pngs_from_catalog.py` is stamped into each
  `metadata.json`; bump it when rendering changes and the next run redoes every
  dataset rendered by an older version.
- A dataset's `metadata.json` also lives in this repo under
  `../metadata/<event_id>/<dataset_id>/`; when PNGs for a new or changed dataset
  are uploaded, copy its new `metadata.json` there too, so the overlay bounds
  match the image.
- `../metadata/<event_id>/<dataset_id>/layers.json` (single-layer downloads) is
  not made here; it comes from `ops/viewer/build_layer_index.py` in
  `cmspeed/coseis-sar`.
