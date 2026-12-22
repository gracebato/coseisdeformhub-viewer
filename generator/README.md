# Viewer data tools

Everything the viewer loads besides its page is built here from the COSEIS archive:

| Tool | Writes |
|---|---|
| `build_catalog.py` | `../catalog.json`, `../metadata/<event_id>/<dataset_id>/metadata.json` |
| `build_urgent_catalog.py` | `../catalog_urgent.json`, `../metadata_urgent/...` (urgent-response tab) |
| `generate_stac_catalog.py` | `../stac/` |
| `build_layer_index.py` | `layers.json` next to each `metadata.json` (single-layer downloads) |
| `generate_pngs_from_catalog.py` | the PNGs and their `metadata.json`, in `data/` |
| `sync_to_s3.py` | uploads the PNGs to the folder the page loads them from |

`archive_urls.py` holds the archive's public address, `sequence_rules.py` the rule for which
earthquakes a product contains, and `excluded_jobs.json` the datasets left out of the viewer.

The PNGs render every dataset in `../catalog.json`: `los.png`, `wrapped.png`,
`wrapped_overlay.png` (the map overlay), `range.png`, `azimuth.png`, plus a `metadata.json`
(bounds, stats, color limits). Output goes to `data/pngs/<event_id>/<dataset_id>/`, which is then
synced to the S3 folder the viewer loads images from (`imageBaseUrl` in
`assets/coseisdeformhub_viewer.html`).

## Setup

Install [pixi](https://pixi.sh), then from this folder:

```bash
pixi install
```

## Inputs

- **A local copy of the archive** (`ARCHIVE_ROOT`), laid out like `COSEIS-ONE_STOP_SHOP/` on
  aria-share: `HISTORIC_EVENTS/`, `ARCHIVED_EVENTS/`, `URGENT_RESPONSE/` and
  `MANIFESTS/precise_queue/`. Its files must be identical to the hosted ones (the layer indexes
  record byte offsets). Set the path in your shell, never in a tracked file.
- **The COSEIS SAR catalogue** (`earthquake_info_*.json`, from coseis-sar): one entry per event,
  with its products (jobs) and the other earthquakes inside them.
- **USGS** event details for the urgent tab, fetched once and cached in `data/usgs_cache.json`.
  Behind a TLS-inspecting proxy, set `SSL_CERT_FILE` to the system CA bundle.

## Updating the viewer

After products are added to or replaced in the archive, from this folder:

```bash
export ARCHIVE_ROOT=/path/to/archive
export DEFORMHUB_NC_ROOT=$ARCHIVE_ROOT/HISTORIC_EVENTS

# 1. catalogs (the urgent one reads ../catalog.json, so build it second)
pixi run python build_catalog.py --catalogue /path/to/earthquake_info_<...>.json --mirror $ARCHIVE_ROOT
pixi run python build_urgent_catalog.py --archive $ARCHIVE_ROOT
pixi run python generate_stac_catalog.py

# 2. single-layer indexes, for new datasets and for any product file replaced under the same name
pixi run python build_layer_index.py --mirror $ARCHIVE_ROOT [--only DATASET_ID ...]
pixi run python build_layer_index.py --mirror $ARCHIVE_ROOT --catalog ../catalog_urgent.json \
    --out ../metadata_urgent [--only DATASET_ID ...]

# 3. PNGs (see Run below; finished datasets are skipped), then upload them (see Upload)

# 4. copy the rendered metadata.json files into the repo
rsync -am --include='*/' --include='metadata.json' --exclude='*' data/pngs/ ../metadata/
rsync -am --include='*/' --include='metadata.json' --exclude='*' data/pngs_urgent/ ../metadata_urgent/
```

If images of existing datasets changed, bump `imageVersion` in
`../assets/coseisdeformhub_viewer.html` (see Upload). Then commit `../catalog*.json`,
`../metadata*/`, `../stac/` and the page in one PR, and merge it only after the PNGs and any
replaced products are on aria-share.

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
`--start N` / `--limit N`, `--catalog PATH`, `--output-dir DIR`.

### Urgent-response tab

The urgent tab has its own catalog and image folder. Its `.nc` files are in
`URGENT_RESPONSE/`, next to `HISTORIC_EVENTS/`, and are found from the same
`DEFORMHUB_NC_ROOT`:

```bash
pixi run python generate_pngs_from_catalog.py \
    --catalog ../catalog_urgent.json --output-dir data/pngs_urgent
```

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
# urgent-response tab
pixi run python sync_to_s3.py --bucket <bucket> --profile <profile> \
    --source data/pngs_urgent --prefix pngs_urgent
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
- **Azimuth offsets:** values from the `.nc`, with the sign stored in the
  product (no flip), so the PNG matches what a user downloads. The archive's
  `azimuthPixelOffsets` are positive *along* the flight direction on both
  ascending and descending tracks (topsApp writes them positive against it; the
  archive flips the layer and says so in its description).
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
  `../metadata/<event_id>/<dataset_id>/` (`../metadata_urgent/` for the urgent tab); when PNGs for a new or changed dataset
  are uploaded, copy its new `metadata.json` there too, so the overlay bounds
  match the image.
- `layers.json` (single-layer downloads) comes from `build_layer_index.py`;
  rebuild it whenever a product file changes, even under the same name, or the
  viewer falls back to the full netCDF.
