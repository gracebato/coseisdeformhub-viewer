#!/usr/bin/env python
"""
Generate cached PNGs (los, wrapped_phase, range_offset, azimuth_offset) for every
job in the earthquake job catalog JSON, using each job's product_nc_url.

The source NetCDF files (~3-4GB each) are read in place from --local-root
($DEFORMHUB_NC_ROOT); PNGs + metadata.json go to <--output-dir>/<event_id>/<job_id>/
(default data/pngs).
Files missing locally are skipped unless --allow-download is given (downloads cost
S3 egress). Already-completed jobs are skipped, so the script is safe to interrupt
and re-run.
"""

import argparse
import json
import os
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))  # deformhub/ and generate_watermask.py

import numpy as np
import rasterio
import matplotlib
matplotlib.use('Agg')
from matplotlib.figure import Figure
import matplotlib.pyplot as plt
from PIL import Image

from deformhub import ARIADisplacementLoader
from generate_watermask import generate_watermask as build_watermask_file

HERE = Path(__file__).parent
DEFAULT_CATALOG = HERE.parent / 'catalog.json'  # the viewer's own catalog
CACHE_DIR = HERE / 'data' / 'cache'
OUTPUT_DIR = HERE / 'data' / 'pngs'
LOG_PATH = OUTPUT_DIR / '_generation_log.jsonl'  # per-shard name when --shard is used
WATERMASK_TMP_DIR = CACHE_DIR / f'_watermask_tmp_{os.getpid()}'  # per process: parallel shards
EXCLUDED_JOBS_PATH = HERE / 'excluded_jobs.json'

# Bump when the rendering changes so already-generated jobs get redone.
# 2: azimuth offsets signed + = along flight direction for both orbits; range and
#    azimuth offsets get their own color scale instead of borrowing the LOS one.
# 3: azimuth offsets shown with the sign stored in the .nc (no flip); the archive's
#    .nc files now store + = along flight direction on both orbits.
PNG_VERSION = 3
OFFSET_CLIP_PERCENTILE = 98  # offsets are quantized (~0.2 m azimuth steps) with
                             # multi-meter decorrelated patches (p99 hit ±5 m on Ridgecrest D144)
OFFSET_MIN_STEPS = 3  # ...but never narrower than 3 quantization steps

PLOT_FILES = ['los.png', 'wrapped.png', 'wrapped_overlay.png', 'range.png', 'azimuth.png']
WAVELENGTH_M = 0.0556  # Sentinel-1 wavelength
MAX_OVERLAY_DIM = 4096  # cap wrapped_overlay.png dimensions: keeps it under common
                        # WebGL max-texture-size limits and reasonable to download


def load_jobs(catalog_path):
    """Flatten the catalog JSON into a list of per-job dicts.

    Accepts either the viewer's catalog.json ({"events": [{..., "datasets": [...]}]},
    from the coseisdeformhub-viewer repo) or the older event/job catalog (a list of
    events, each with "jobs")."""
    with open(catalog_path) as f:
        events = json.load(f)

    if isinstance(events, dict) and 'events' in events:
        return load_viewer_jobs(events['events'])

    jobs = []
    for event in events:
        epicenter = event.get('epicenter', {})
        usgs_url = epicenter.get('usgs_event_url', '')
        event_id = usgs_url.rstrip('/').split('/')[-1] if usgs_url else None
        if not event_id:
            continue
        for job in event.get('jobs', []):
            nc_url = job.get('downloads', {}).get('product_nc_url')
            job_id = job.get('original_job_name')
            if not nc_url or not job_id:
                continue
            jobs.append({
                'event_id': event_id,
                'event_title': event.get('title', event_id),
                'epicenter': epicenter,
                'job_id': job_id,
                'orbit': job.get('orbit'),
                'track': job.get('track'),
                'nc_url': nc_url,
            })
    return jobs


def load_viewer_jobs(events):
    jobs = []
    for event in events:
        epi = event.get('epicenter', {})
        for ds in event.get('datasets', []):
            if not ds.get('url') or not ds.get('dataset_id'):
                continue
            jobs.append({
                'event_id': event['event_id'],
                'event_title': event.get('location') or event.get('name') or event['event_id'],
                'epicenter': {'latitude': epi.get('lat'), 'longitude': epi.get('lon')},
                'job_id': ds['dataset_id'],
                'orbit': ds.get('orbit_direction'),
                'track': ds.get('track'),
                'nc_url': ds['url'],
            })
    return jobs


def load_excluded_jobs():
    """job_id -> reason, for jobs confirmed permanently unusable (e.g. near-zero
    coherence in the source product) that should never be (re)generated."""
    if not EXCLUDED_JOBS_PATH.exists():
        return {}
    with open(EXCLUDED_JOBS_PATH) as f:
        return json.load(f)


def already_done(job_dir):
    meta_path = job_dir / 'metadata.json'
    if not meta_path.exists() or not all((job_dir / f).exists() for f in PLOT_FILES):
        return False
    try:
        with open(meta_path) as f:
            return json.load(f).get('png_version', 1) >= PNG_VERSION
    except (OSError, ValueError):
        return False


def log_result(record, log_path=LOG_PATH):
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, 'a') as f:
        f.write(json.dumps(record) + '\n')


def make_title(job):
    parts = [job['event_title']]
    track_bit = f"{job['orbit'] or ''} track {job['track'] or ''}".strip()
    if track_bit:
        parts.append(track_bit)
    return '\n'.join(parts)


def epicenter_lonlat(job):
    epi = job['epicenter']
    return epi.get('longitude'), epi.get('latitude')


def symmetric_limits(values, percentile, default=0.5, min_steps=None):
    """Symmetric (-v, v) color limits at the given percentile of |values|.

    min_steps: for quantized data (pixel offsets come in ~0.22 m azimuth /
    ~0.04 m range steps), keep v at least this many quantization steps wide.
    Otherwise a noise-only track's percentile lands on the first step and
    every nonzero pixel is drawn fully saturated.
    """
    values = np.asarray(values)
    values = np.abs(values[np.isfinite(values)])
    if values.size == 0:
        return -default, default
    v = float(np.percentile(values, percentile))
    if min_steps:
        nonzero = values[values > 0]
        if nonzero.size:
            step = float(np.percentile(nonzero, 1))  # smallest nonzero step
            v = max(v, min_steps * step)
    if v <= 0:
        v = float(values.max()) or default
    return -v, v


def plot_scalar_map(da, title, cmap, vmin, vmax, cbar_label, lon, lat, out_path):
    fig = Figure(figsize=(10, 6), dpi=100)
    ax = fig.add_subplot(111)
    da.plot(ax=ax, cmap=cmap, vmin=vmin, vmax=vmax,
            cbar_kwargs={'label': cbar_label})

    if lon is not None and lat is not None:
        ax.plot(lon, lat, marker='*', markersize=15,
                markeredgecolor='black', markerfacecolor='yellow',
                linewidth=1.5)

    ax.set_title(title)
    ax.set_xlabel('Longitude')
    ax.set_ylabel('Latitude')
    fig.tight_layout()
    fig.savefig(out_path, format='png', bbox_inches='tight', dpi=100)
    plt.close(fig)


def _mercator_y(lat_deg):
    return np.log(np.tan(np.pi / 4 + np.deg2rad(lat_deg) / 2))


def resample_rows_to_mercator(img, lats):
    """Re-space the rows of a north-up image on a regular lat grid so they are
    evenly spaced in Web Mercator y.

    The viewer pins the PNG to its lat/lon corner bounds and the map stretches
    it linearly in Mercator y, so an equirectangular image lands too far north
    in the middle (~1.5 km for a 3-degree-tall frame at 35N). Corner rows stay
    the same, so the bounds in metadata.json are unchanged.
    """
    n = img.shape[0]
    if n < 2:
        return img
    y = np.linspace(_mercator_y(lats[0]), _mercator_y(lats[-1]), n)
    lat_out = np.rad2deg(2 * np.arctan(np.exp(y)) - np.pi / 2)
    rows = np.rint((lat_out - lats[0]) / (lats[-1] - lats[0]) * (n - 1)).astype(int)
    return img[np.clip(rows, 0, n - 1)]


def plot_wrapped_overlay(wrp, y_vals, out_path):
    """Render a transparent, unlabeled RGBA PNG of wrapped phase for map overlay.

    Pixel grid must align 1:1 with the data bounds (no matplotlib padding/axes),
    so this uses PIL directly rather than a matplotlib figure.
    """
    wrp_normalized = (wrp + np.pi) / (2 * np.pi)  # -pi..pi -> 0..1
    jet_cmap = plt.get_cmap('jet')
    rgba = jet_cmap(wrp_normalized)

    invalid_mask = np.isnan(wrp)
    rgba[invalid_mask, 3] = 0

    rgba_uint8 = (rgba * 255).astype(np.uint8)

    # If y is increasing (first row is south), flip vertically so the image
    # is drawn north-up like the map expects.
    lats = np.asarray(y_vals, dtype=float)
    if not (len(y_vals) > 1 and y_vals[0] > y_vals[-1]):
        rgba_uint8 = np.flipud(rgba_uint8)
        lats = lats[::-1]

    rgba_uint8 = resample_rows_to_mercator(rgba_uint8, lats)

    img = Image.fromarray(rgba_uint8, mode='RGBA')
    img.thumbnail((MAX_OVERLAY_DIM, MAX_OVERLAY_DIM), Image.LANCZOS)
    img.save(out_path, format='PNG')


def unavailable_placeholder(text, out_path):
    fig = Figure(figsize=(10, 6), dpi=100)
    ax = fig.add_subplot(111)
    ax.text(0.5, 0.5, text, ha='center', va='center', fontsize=14, color='gray')
    ax.set_xlim(0, 1)
    ax.set_ylim(0, 1)
    ax.axis('off')
    fig.savefig(out_path, format='png', bbox_inches='tight', dpi=100)
    plt.close(fig)


def mask_fill_value(da):
    """Mask a DataArray's own NetCDF fill/nodata value out as NaN.

    Each ARIA COSEIS grid (losDisplacement, rangePixelOffsets, azimuthPixelOffsets)
    carries its own _FillValue for pixels outside the actual radar swath (the raster
    grid is rectangular but the swath is diagonal). Masking on this, rather than
    connectedComponents or an external land/water mask, removes just that out-of-swath
    padding without touching in-swath low-coherence pixels.
    """
    nodata = da.rio.nodata
    if nodata is None:
        return da
    return da.where(da != nodata)


def compute_watermask(reference_da):
    """Return a boolean array (True = land/valid, False = water) matched to
    reference_da's exact grid, using ESA World Cover 2021 via generate_watermask.

    Only the reference's transform/CRS/shape are needed, not its pixel values,
    so a small dummy raster is written instead of the full data array.
    """
    WATERMASK_TMP_DIR.mkdir(parents=True, exist_ok=True)
    ref_tif = WATERMASK_TMP_DIR / 'ref.tif'
    mask_tif = WATERMASK_TMP_DIR / 'watermask.tif'

    height, width = reference_da.shape[-2], reference_da.shape[-1]
    with rasterio.open(
        ref_tif, 'w', driver='GTiff',
        height=height, width=width, count=1,
        dtype='uint8', crs=reference_da.rio.crs,
        transform=reference_da.rio.transform(),
        compress='lzw',
    ) as dst:
        dst.write(np.zeros((height, width), dtype='uint8'), 1)

    try:
        out_path = build_watermask_file(
            ref_file=str(ref_tif),
            source_name='esa_world_cover_2021',
            out_dir=str(WATERMASK_TMP_DIR),
            output_name='watermask.tif',
        )
        with rasterio.open(out_path) as src:
            water_arr = src.read(1)
        return water_arr.astype(bool)
    finally:
        ref_tif.unlink(missing_ok=True)
        mask_tif.unlink(missing_ok=True)


# Archive folders a product URL can point into; local_root is HISTORIC_EVENTS and the
# others are its siblings (e.g. URGENT_RESPONSE for the viewer's urgent-response tab).
ARCHIVE_FOLDERS = ('HISTORIC_EVENTS', 'URGENT_RESPONSE')


def resolve_nc_source(nc_url: str, local_root: str | None,
                      allow_download: bool = False) -> str | None:
    """Map an aria-share product_nc_url onto local_root (the server's
    HISTORIC_EVENTS directory, or its URGENT_RESPONSE sibling) so the .nc is read in
    place instead of downloaded. If the file isn't there, return the URL only with
    allow_download (downloads cost S3 egress); otherwise return None and the job fails."""
    local_path = None
    for folder in ARCHIVE_FOLDERS:
        marker = f'/{folder}/'
        if local_root and marker in nc_url:
            base = Path(local_root)
            if folder != 'HISTORIC_EVENTS':
                base = base.parent / folder
            local_path = base / nc_url.split(marker, 1)[1]
            if local_path.exists():
                return str(local_path)
            break
    if allow_download:
        print(f"  (not found locally: {local_path}, downloading instead)")
        return nc_url
    print(f"  (not found locally: {local_path}; skipping, pass --allow-download to fetch it)")
    return None


def cleanup_cache_file(nc_url):
    cache_filename = nc_url.split('/')[-1]
    cache_path = CACHE_DIR / cache_filename
    tmp_path = cache_path.with_suffix('.tmp')
    if cache_path.exists():
        cache_path.unlink()
    if tmp_path.exists():
        tmp_path.unlink()


def process_job(loader, job, job_dir, keep_nc=False, local_root=None, allow_download=False):
    """Download (or read locally) the job's nc file, render all 4 PNGs + metadata,
    then clean up any downloaded copy.

    Returns (ok: bool, error: str | None).
    """
    nc_url = job['nc_url']
    nc_source = resolve_nc_source(nc_url, local_root, allow_download)
    if nc_source is None:
        return False, 'not found locally (downloads disabled)'
    job_dir.mkdir(parents=True, exist_ok=True)
    lon, lat = epicenter_lonlat(job)
    base_title = make_title(job)

    try:
        los = loader.load_los_displacement(nc_source)
        conn_comp = loader.load_connected_components(nc_source)
        mask = conn_comp > 0
        los_masked = los.where(mask)

        los_values = los_masked.values[~np.isnan(los_masked.values)]
        if len(los_values) > 0:
            vmin = float(np.percentile(los_values, 2))
            vmax = float(np.percentile(los_values, 98))
            vmax_abs = max(abs(vmin), abs(vmax))
            vmin, vmax = -vmax_abs, vmax_abs
        else:
            vmin, vmax = -0.5, 0.5

        plot_scalar_map(
            los_masked, f"{base_title}\nLOS Displacement", 'RdBu_r',
            vmin, vmax, 'LOS Displacement (m)', lon, lat, job_dir / 'los.png'
        )

        color_limits = {'los': (vmin, vmax)}
        watermask = compute_watermask(los)

        los_valid = mask_fill_value(los).where(watermask)
        unw = (4 * np.pi / WAVELENGTH_M) * los_valid
        wrp = np.angle(np.exp(1j * unw))
        wrapped_da = los.copy(data=wrp)
        plot_scalar_map(
            wrapped_da, f"{base_title}\nWrapped Phase", 'jet',
            -np.pi, np.pi, 'Phase (radians)', lon, lat, job_dir / 'wrapped.png'
        )
        plot_wrapped_overlay(wrp, wrapped_da.y.values, job_dir / 'wrapped_overlay.png')

        try:
            range_off = mask_fill_value(loader.load_range_offsets(nc_source)).where(watermask)
            rg_lim = symmetric_limits(range_off.values, OFFSET_CLIP_PERCENTILE, min_steps=OFFSET_MIN_STEPS)
            color_limits['range'] = rg_lim
            plot_scalar_map(
                range_off, f"{base_title}\nRange Pixel Offsets", 'RdBu_r',
                *rg_lim, 'Range Offset (m, + = toward satellite)', lon, lat, job_dir / 'range.png'
            )
        except Exception as e:
            unavailable_placeholder('Range offsets not available', job_dir / 'range.png')
            print(f"    (range offsets unavailable: {e})")

        try:
            # Shown with the sign stored in the .nc, as for range offsets: the PNG
            # matches the product a user downloads. The archive's azimuthPixelOffsets
            # are + along the flight direction on both orbits (topsApp's raw output is
            # + against it; the archive flips it, see the layer's description).
            az_off = mask_fill_value(loader.load_azimuth_offsets(nc_source)).where(watermask)
            az_lim = symmetric_limits(az_off.values, OFFSET_CLIP_PERCENTILE, min_steps=OFFSET_MIN_STEPS)
            color_limits['azimuth'] = az_lim
            plot_scalar_map(
                az_off, f"{base_title}\nAzimuth Pixel Offsets", 'RdBu_r',
                *az_lim, 'Azimuth Offset (m, + = along flight)', lon, lat, job_dir / 'azimuth.png'
            )
        except Exception as e:
            unavailable_placeholder('Azimuth offsets not available', job_dir / 'azimuth.png')
            print(f"    (azimuth offsets unavailable: {e})")

        metadata = {
            'event_id': job['event_id'],
            'job_id': job['job_id'],
            'event_title': job['event_title'],
            'png_version': PNG_VERSION,
            'color_limits': {k: [round(a, 4), round(b, 4)] for k, (a, b) in color_limits.items()},
            'orbit': job['orbit'],
            'track': job['track'],
            'nc_url': nc_url,
            'stats': {
                'min': float(np.min(los_values)) if len(los_values) else None,
                'max': float(np.max(los_values)) if len(los_values) else None,
                'mean': float(np.mean(los_values)) if len(los_values) else None,
                'std': float(np.std(los_values)) if len(los_values) else None,
            },
            'bounds': {
                'lon_min': float(los_masked.x.min()),
                'lon_max': float(los_masked.x.max()),
                'lat_min': float(los_masked.y.min()),
                'lat_max': float(los_masked.y.max()),
            },
        }
        with open(job_dir / 'metadata.json', 'w') as f:
            json.dump(metadata, f, indent=2)

        return True, None

    except Exception as e:
        traceback.print_exc()
        return False, f"{type(e).__name__}: {e}"

    finally:
        if not keep_nc:
            cleanup_cache_file(nc_url)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--catalog', default=str(DEFAULT_CATALOG))
    parser.add_argument('--limit', type=int, default=None, help='Process at most N jobs')
    parser.add_argument('--start', type=int, default=0, help='Skip the first N jobs')
    parser.add_argument('--only-job-id', default=None, help='Process only this job_id')
    parser.add_argument('--shard', default=None, metavar='I/N',
                        help='Process only every Nth job starting at I (0-based), e.g. 0/6 ... 5/6, '
                             'to split a run across N parallel processes')
    parser.add_argument('--event-id', action='append', default=None,
                        help='Process only jobs of this event_id (repeatable)')
    parser.add_argument('--keep-nc', action='store_true', help='Do not delete downloaded .nc files')
    parser.add_argument('--local-root', default=os.environ.get('DEFORMHUB_NC_ROOT'),
                        help='Local HISTORIC_EVENTS directory to read .nc files from instead of '
                             'downloading (default: $DEFORMHUB_NC_ROOT)')
    parser.add_argument('--output-dir', default=str(OUTPUT_DIR),
                        help='Where PNGs and metadata.json go, as <event_id>/<job_id>/ '
                             '(default: data/pngs; e.g. data/pngs_urgent with '
                             '--catalog ../catalog_urgent.json)')
    parser.add_argument('--allow-download', action='store_true',
                        help='Download .nc files missing from --local-root from aria-share '
                             '(off by default: downloads cost S3 egress)')
    args = parser.parse_args()
    if not args.local_root and not args.allow_download:
        parser.error('set --local-root or $DEFORMHUB_NC_ROOT (or pass --allow-download '
                     'to download every .nc from aria-share, which costs S3 egress)')

    jobs = load_jobs(args.catalog)
    print(f"Loaded {len(jobs)} jobs with product_nc_url from catalog")

    if args.event_id:
        jobs = [j for j in jobs if j['event_id'] in args.event_id]

    if args.only_job_id:
        jobs = [j for j in jobs if j['job_id'] == args.only_job_id]
    else:
        excluded = load_excluded_jobs()
        if excluded:
            before = len(jobs)
            jobs = [j for j in jobs if j['job_id'] not in excluded]
            skipped = before - len(jobs)
            if skipped:
                print(f"Skipping {skipped} permanently-excluded job(s) (see {EXCLUDED_JOBS_PATH.name})")

    output_dir = Path(args.output_dir)
    log_path = output_dir / LOG_PATH.name
    if args.shard:
        i, n = (int(x) for x in args.shard.split('/'))
        if not 0 <= i < n:
            parser.error('--shard must be I/N with 0 <= I < N')
        jobs = jobs[i::n]
        log_path = output_dir / f'_generation_log_shard{i}of{n}.jsonl'
        print(f"Shard {i}/{n}: {len(jobs)} jobs")

    jobs = jobs[args.start:]
    if args.limit:
        jobs = jobs[:args.limit]

    loader = ARIADisplacementLoader(cache_dir=str(CACHE_DIR))
    if args.local_root:
        print(f"Reading .nc files from local root: {args.local_root}")

    total = len(jobs)
    done = skipped = failed = 0

    for i, job in enumerate(jobs, 1):
        job_dir = output_dir / job['event_id'] / job['job_id']

        if already_done(job_dir):
            skipped += 1
            print(f"[{i}/{total}] SKIP (already done): {job['event_id']}/{job['job_id']}")
            continue

        print(f"[{i}/{total}] Processing {job['event_id']}/{job['job_id']} "
              f"({job['nc_url'].split('/')[-1]})")
        t0 = time.time()
        ok, err = process_job(loader, job, job_dir, keep_nc=args.keep_nc,
                              local_root=args.local_root, allow_download=args.allow_download)
        elapsed = time.time() - t0

        record = {
            'event_id': job['event_id'],
            'job_id': job['job_id'],
            'nc_url': job['nc_url'],
            'elapsed_s': round(elapsed, 1),
        }
        if ok:
            done += 1
            record['status'] = 'ok'
            print(f"  done in {elapsed:.1f}s")
        else:
            failed += 1
            record['status'] = 'error'
            record['error'] = err
            print(f"  FAILED in {elapsed:.1f}s: {err}")
        log_result(record, log_path)

    print(f"\nDone: {done} ok, {skipped} skipped, {failed} failed, total {total}")


if __name__ == '__main__':
    main()
