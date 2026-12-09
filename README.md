# Coseismic Deformation Hub viewer

Live site: https://gracebato.github.io/coseisdeformhub-viewer/ (deployed from `master`).
PNGs are served from aria-share; everything else is in this repo.

## Adding new products

Run from `generator/` (one-time setup: [generator/README.md](generator/README.md)).

1. **`catalog.json`**: add the event and its datasets (copy an existing entry).
   Update `total_events` and `total_datasets`.
2. **PNGs**: `pixi run python generate_pngs_from_catalog.py --event-id <event_id>`
3. **Upload PNGs**: `pixi run python sync_to_s3.py --bucket aria-share --profile <profile>`
   (run with `--dry-run` first).
4. **`metadata/`**: `rsync -am --include='*/' --include=metadata.json --exclude='*' data/pngs/ ../metadata/`
   Set the event's `bounds` in `catalog.json` to cover its datasets' bounds.
5. **`layers.json`**: `ops/viewer/build_layer_index.py` in `cmspeed/coseis-sar`.
6. **STAC**: `pixi run python generate_stac_catalog.py` (rewrites `../stac/`).
7. **Redid existing PNGs?** Bump `imageVersion` in `assets/coseisdeformhub_viewer.html`.
8. Open a PR to `master`. Merging deploys the site. If the deploy fails, re-run it:
   Actions → Deploy to GitHub Pages → Run workflow.

Sign conventions: LOS and range + = toward the satellite; azimuth + = along the flight direction.
