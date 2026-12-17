#!/usr/bin/env python
"""
Sync locally-generated PNGs to S3, for the static GitHub Pages viewer
(docs/assets/coseisdeformhub_viewer.html) to fetch directly.

Run this locally (or via a cron job on whatever machine runs
generate_pngs_from_catalog.py) whenever you want the live site to pick up
newly-completed events:

    python generator/sync_to_s3.py --bucket my-bucket --profile my-aws-profile

Requires the AWS CLI installed and configured (`aws configure` or
`aws configure sso`, per --profile) with write access to the target bucket --
no credentials needed anywhere else, since the browser only ever does plain
HTTPS GETs against public objects.

catalog.json is NOT uploaded here -- the live viewer's catalogUrl points at
GitHub Pages (this coseisdeformhub-viewer repo), not S3; it is committed here
directly (../catalog.json).

Uploads:
    data/pngs/<event_id>/<dataset_id>/*.png,
              <event_id>/<dataset_id>/metadata.json
        -> s3://bucket/COSEIS-ONE_STOP_SHOP/deformhub-viewer/pngs/<event_id>/<dataset_id>/...
    (this must match imageBaseUrl in the viewer HTML; --source data/pngs_urgent
    --prefix pngs_urgent uploads the urgent-response tab's images)
"""

import subprocess
from pathlib import Path
import argparse

PNG_DIR = Path(__file__).parent / 'data' / 'pngs'


def run(cmd):
    print('+', ' '.join(cmd))
    subprocess.run(cmd, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bucket', required=True, help='S3 bucket name')
    parser.add_argument('--profile', default=None, help='AWS CLI profile to use (e.g. an SSO profile)')
    parser.add_argument('--dry-run', action='store_true', help='Pass --dryrun to aws s3 sync')
    parser.add_argument('--source', default=str(PNG_DIR),
                        help='Local folder to upload (default: data/pngs)')
    parser.add_argument('--prefix', default='pngs',
                        help='Folder under deformhub-viewer/ to upload to (default: pngs; '
                             'pngs_urgent for the urgent-response tab)')
    args = parser.parse_args()

    sync_cmd = [
        'aws', 's3', 'sync', args.source,
        f's3://{args.bucket}/COSEIS-ONE_STOP_SHOP/deformhub-viewer/{args.prefix}/',
        '--exclude', 'catalog.json',
        '--exclude', '_*',  # internal log files: _generation_log.jsonl, _run_full.log, etc.
        '--exclude', '.DS_Store',
        '--exclude', '*/.DS_Store',
        # Browsers re-check within an hour, so regenerated PNGs show up without a hard refresh.
        '--cache-control', 'max-age=3600',
    ]
    if args.profile:
        sync_cmd += ['--profile', args.profile]
    if args.dry_run:
        sync_cmd.append('--dryrun')
    run(sync_cmd)

    print("Done.")


if __name__ == '__main__':
    main()
