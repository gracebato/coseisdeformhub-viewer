#!/usr/bin/env python
"""
Rebuild the STAC catalog (../stac/) for the ARIA COSEIS coseismic displacement
products from ../catalog.json and the per-dataset bounds in ../metadata/.

Structure: 1 root Catalog -> 1 Collection -> 1 Item per dataset/track (not
nested per-event, since all items share the same product type).

    pixi run python generate_stac_catalog.py

Pass --event-id (or --limit N) with --output elsewhere to try a small subset.
"""

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pystac
from pystac.extensions.sar import SarExtension, FrequencyBand, ObservationDirection, Polarization

REPO = Path(__file__).resolve().parent.parent
CATALOG_JSON = REPO / 'catalog.json'

METADATA_BASE_URL = 'https://gracebato.github.io/coseisdeformhub-viewer/metadata'


def parse_date_range(date_range):
    """'20250403 - 20250322' -> (later_date, earlier_date) as UTC datetimes."""
    if not date_range:
        return None, None
    parts = [p.strip() for p in date_range.split('-')]
    if len(parts) != 2:
        return None, None
    d1 = datetime.strptime(parts[0], '%Y%m%d').replace(tzinfo=timezone.utc)
    d2 = datetime.strptime(parts[1], '%Y%m%d').replace(tzinfo=timezone.utc)
    return max(d1, d2), min(d1, d2)


def load_dataset_bounds(event_id, dataset_id, fallback_bounds):
    """Prefer the per-dataset bounds in ../metadata/ (tighter, per-track
    footprint) over catalog.json's event-level bounds (union across all tracks)."""
    metadata_path = REPO / 'metadata' / event_id / dataset_id / 'metadata.json'
    if metadata_path.exists():
        bounds = json.loads(metadata_path.read_text()).get('bounds')
        if bounds:
            return bounds
    return fallback_bounds


def build_item(event, dataset):
    bounds = load_dataset_bounds(event['event_id'], dataset['dataset_id'], event['bounds'])
    bbox = [bounds['lon_min'], bounds['lat_min'], bounds['lon_max'], bounds['lat_max']]
    geometry = {
        'type': 'Polygon',
        'coordinates': [[
            [bounds['lon_min'], bounds['lat_min']],
            [bounds['lon_max'], bounds['lat_min']],
            [bounds['lon_max'], bounds['lat_max']],
            [bounds['lon_min'], bounds['lat_max']],
            [bounds['lon_min'], bounds['lat_min']],
        ]],
    }

    end_dt, start_dt = parse_date_range(dataset.get('date_range'))
    item_datetime = end_dt  # STAC requires a single `datetime`; use the later (secondary) acquisition

    event_id = event['event_id']
    dataset_id = dataset['dataset_id']

    item = pystac.Item(
        id=dataset_id,
        geometry=geometry,
        bbox=bbox,
        datetime=item_datetime,
        properties={
            'title': f"{event['name']} — {dataset['name']}",
            'start_datetime': start_dt.isoformat() if start_dt else None,
            'end_datetime': end_dt.isoformat() if end_dt else None,
            'coseis:event_id': event_id,
            'coseis:event_name': event['name'],
            'coseis:magnitude': event['magnitude'],
            'coseis:event_date': event['date'],
            'coseis:pager_alert': event.get('metadata', {}).get('pager_alert'),
            'coseis:depth_km': event.get('metadata', {}).get('depth_km'),
            'sat:orbit_state': dataset.get('orbit_direction'),
            'coseis:track': dataset.get('track'),
            'coseis:satellites': dataset.get('satellite'),
        },
    )

    sar = SarExtension.ext(item, add_if_missing=True)
    sar.apply(
        instrument_mode='IW',
        frequency_band=FrequencyBand.C,
        polarizations=[Polarization.VV],  # ARIA COSEIS granules are single-pol VV ("1SSV")
        product_type='COSEIS_DISPLACEMENT',
        observation_direction=ObservationDirection.RIGHT,  # Sentinel-1 is right-looking
    )

    usgs_url = event.get('metadata', {}).get('usgs_event_url')
    if usgs_url:
        item.add_link(pystac.Link(rel='via', target=usgs_url, title='USGS event page'))

    item.add_asset('metadata', pystac.Asset(
        href=f"{METADATA_BASE_URL}/{event_id}/{dataset_id}/metadata.json",
        title='Statistics and bounds',
        media_type=pystac.MediaType.JSON,
        roles=['metadata'],
    ))

    item.add_asset('source', pystac.Asset(
        href=dataset['url'],
        title='Source COSEIS NetCDF product',
        media_type='application/x-netcdf',
        roles=['data'],
    ))

    return item


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', default=str(REPO / 'stac'))
    parser.add_argument('--event-id', default=None, help='Only include this event (for prototyping)')
    parser.add_argument('--limit', type=int, default=None, help='Only include the first N events')
    args = parser.parse_args()

    catalog_data = json.loads(CATALOG_JSON.read_text())
    events = catalog_data['events']

    if args.event_id:
        events = [e for e in events if e['event_id'] == args.event_id]
        if not events:
            print(f"No event found with id {args.event_id}", file=sys.stderr)
            sys.exit(1)
    elif args.limit:
        events = events[:args.limit]

    collection = pystac.Collection(
        id='aria-coseis-displacement',
        description=(
            'ARIA COSEIS coseismic displacement products (LOS displacement, '
            'wrapped phase, range/azimuth pixel offsets) derived from Sentinel-1 '
            'InSAR pairs spanning global M6+ earthquakes, 2014-present. '
            'Sign conventions in the source NetCDF: losDisplacement and rangePixelOffsets '
            'are positive for ground motion toward the satellite; azimuthPixelOffsets are '
            'positive for motion opposite to the satellite flight direction (the viewer\'s '
            'azimuth images are negated, so + = along the flight direction).'
        ),
        extent=pystac.Extent(
            spatial=pystac.SpatialExtent([[-180, -90, 180, 90]]),
            temporal=pystac.TemporalExtent([[datetime(2014, 1, 1, tzinfo=timezone.utc), None]]),
        ),
        title='ARIA COSEIS Coseismic Displacement Products',
        license='proprietary',
        keywords=['InSAR', 'Sentinel-1', 'earthquake', 'coseismic', 'displacement', 'SAR'],
    )

    item_count = 0
    for event in events:
        for dataset in event['datasets']:
            item = build_item(event, dataset)
            collection.add_item(item)
            item_count += 1

    collection.update_extent_from_items()

    catalog = pystac.Catalog(
        id='coseisdeformhub',
        description='Coseismic Deformation Hub — STAC catalog of ARIA COSEIS displacement products',
        title='Coseismic Deformation Hub',
    )
    catalog.add_child(collection)

    output_dir = Path(args.output)
    catalog.normalize_hrefs(str(output_dir))
    catalog.save(catalog_type=pystac.CatalogType.SELF_CONTAINED)

    print(f"Wrote STAC catalog: 1 collection, {item_count} items -> {output_dir}")


if __name__ == '__main__':
    main()
