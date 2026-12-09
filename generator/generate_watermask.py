#!/usr/bin/env python3
"""
CLI tool to generate a water mask file matched to a reference raster.

This script downloads land cover data from various sources (e.g., esa_world_cover_2021)
and creates a water mask reprojected to match the extent, resolution, and CRS of a
reference raster file.

Example usage:
    python generate_watermask reference.tif
    python generate_watermask reference.tif -s esa_world_cover_2021
    python generate_watermask reference.tif --source esa_world_cover_2021 --out-dir ./output
    python generate_watermask --bbox -122.5 37.5 -122.0 38.0
    python generate_watermask --bbox -122.5 37.5 -122.0 38.0 --crs utm
    python generate_watermask --bbox -122.5 37.5 -122.0 38.0 --crs EPSG:32610

MG BATO
2026
"""

import argparse
import os
from os import fspath
from pathlib import Path
from typing import NamedTuple

import affine
import numpy as np
import rasterio
from osgeo import gdal
from pyproj import CRS, Proj
from rasterio.warp import Resampling, reproject

from tile_mate import get_raster_from_tiles


class Bbox(NamedTuple):
    """Bounding box named tuple, defining extent in cartesian coordinates."""
    left: float
    bottom: float
    right: float
    top: float


def get_raster_crs(filename) -> CRS:
    """Get the CRS from a file."""
    ds = gdal.Open(fspath(filename))
    return CRS.from_wkt(ds.GetProjection())


def get_raster_bounds(filename) -> Bbox:
    """Get the (left, bottom, right, top) bounds of the image."""
    ds = gdal.Open(fspath(filename))
    gt = ds.GetGeoTransform()
    xsize, ysize = ds.RasterXSize, ds.RasterYSize

    # Apply geotransform to get coordinates
    left = gt[0]
    top = gt[3]
    right = gt[0] + xsize * gt[1] + ysize * gt[2]
    bottom = gt[3] + xsize * gt[4] + ysize * gt[5]

    return Bbox(left, bottom, right, top)


def get_raster_xysize(filename) -> tuple[int, int]:
    """Get the xsize/ysize of a GDAL-readable raster."""
    ds = gdal.Open(fspath(filename))
    xsize, ysize = ds.RasterXSize, ds.RasterYSize
    ds = None
    return xsize, ysize


def get_utm_epsg(lon: float, lat: float) -> int:
    """Get UTM EPSG code for a given lon/lat coordinate."""
    zone = int((lon + 180) / 6) + 1
    if lat >= 0:
        return 32600 + zone  # Northern hemisphere
    else:
        return 32700 + zone  # Southern hemisphere


def generate_watermask(ref_file: str = None,
                       source_name: str = 'esa_world_cover_2021',
                       out_dir: str = './',
                       output_name: str = None,
                       bbox: list = None,
                       output_crs: str = 'latlon') -> str:
    """
    Generate a water mask file matched to a reference raster or bounding box.

    Parameters
    ----------
    ref_file : str, optional
        Path to reference raster file (e.g., unwrapped interferogram)
    source_name : str
        Land cover source name (e.g., 'esa_world_cover_2021')
    out_dir : str
        Output directory for the mask file
    output_name : str, optional
        Custom output filename. If None, uses '{source_name}_mask.tif'
    bbox : list, optional
        Bounding box in geographic coordinates [west, south, east, north].
        If provided without ref_file, downloads mask for this extent.
    output_crs : str, optional
        Output CRS: 'latlon' (EPSG:4326), 'utm' (auto-detect UTM zone),
        or EPSG code (e.g., 'EPSG:32610'). Default is 'latlon'.
        Only used when ref_file is not provided.

    Returns
    -------
    str
        Path to the generated mask file
    """
    if ref_file is not None:
        # Get reference file properties
        crs = get_raster_crs(ref_file)
        out_bounds = get_raster_bounds(ref_file)

        # Get lat/lon bounds for mask download
        src_proj = Proj(crs.to_wkt())
        e_lon, n_lat = src_proj(out_bounds.left, out_bounds.top, inverse=True)
        w_lon, s_lat = src_proj(out_bounds.right, out_bounds.bottom, inverse=True)
        geo_bounds = [e_lon, s_lat, w_lon, n_lat]

        # Override with user-specified bbox if provided
        if bbox is not None:
            geo_bounds = bbox

        # Get reference transform and size
        with rasterio.open(ref_file) as src:
            reference_gt = src.transform
        resize_col, resize_row = get_raster_xysize(ref_file)
    elif bbox is not None:
        # No reference file, use bbox directly
        geo_bounds = bbox
        # Determine output CRS
        if output_crs.lower() == 'latlon':
            crs = CRS.from_epsg(4326)
        elif output_crs.lower() == 'utm':
            # Auto-detect UTM zone from bbox center
            center_lon = (bbox[0] + bbox[2]) / 2
            center_lat = (bbox[1] + bbox[3]) / 2
            epsg_code = get_utm_epsg(center_lon, center_lat)
            crs = CRS.from_epsg(epsg_code)
            print(f'Auto-detected UTM zone: EPSG:{epsg_code}')
        elif output_crs.upper().startswith('EPSG:'):
            epsg_code = int(output_crs.split(':')[1])
            crs = CRS.from_epsg(epsg_code)
        else:
            try:
                epsg_code = int(output_crs)
                crs = CRS.from_epsg(epsg_code)
            except ValueError:
                raise ValueError(f"Invalid output_crs: {output_crs}. Use 'latlon', 'utm', or EPSG code.")
        reference_gt = None
        resize_col, resize_row = None, None
    else:
        raise ValueError("Must provide either ref_file or bbox")

    # Download land cover data
    print(f'Downloading land cover from source: {source_name}')
    print(f'Geographic bounds: {geo_bounds}')

    dat_arr, dat_prof = get_raster_from_tiles(geo_bounds,
                                               tile_shortname=source_name)

    # Create water mask
    # For ESA World Cover: 80 = permanent water bodies
    if source_name == 'esa_world_cover_2021':
        dat_arr[dat_arr == 80] = 0  # Water = 0 (masked)
        dat_arr[dat_arr != 0] = 1   # Non-water = 1 (valid)

    dat_arr = dat_arr.astype('uint8')
    print(f'Water mask created from source {source_name}')

    # Set output filename
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    if output_name is None or output_name == '':
        output_name = os.path.join(out_dir, f'{source_name}_mask.tif')
    else:
        # Ensure .tif extension
        if not output_name.lower().endswith('.tif'):
            output_name = output_name + '.tif'
        output_name = os.path.join(out_dir, output_name)

    # Resample and write output
    if ref_file is not None:
        print(f'Reprojecting mask to match reference raster...')
        print(f'Output size: {resize_col} x {resize_row}')

        with rasterio.open(output_name, 'w',
                           height=resize_row, width=resize_col,
                           count=1,
                           dtype='uint8',
                           crs=crs,
                           transform=affine.Affine(*reference_gt)) as dst:
            reproject(
                source=dat_arr,
                destination=rasterio.band(dst, 1),
                src_transform=dat_prof['transform'],
                src_crs=dat_prof['crs'],
                dst_transform=reference_gt,
                dst_crs=crs,
                resampling=Resampling.nearest
            )
    else:
        # Write mask for bbox-only mode
        if crs == dat_prof['crs']:
            # No reprojection needed (latlon output)
            print(f'Writing mask in native projection (EPSG:4326)...')
            with rasterio.open(output_name, 'w',
                               height=dat_arr.shape[0], width=dat_arr.shape[1],
                               count=1,
                               dtype='uint8',
                               crs=dat_prof['crs'],
                               transform=dat_prof['transform']) as dst:
                dst.write(dat_arr, 1)
        else:
            # Reproject to requested CRS (e.g., UTM)
            from rasterio.warp import calculate_default_transform
            print(f'Reprojecting mask to {crs}...')
            dst_transform, dst_width, dst_height = calculate_default_transform(
                dat_prof['crs'], crs,
                dat_arr.shape[1], dat_arr.shape[0],
                left=geo_bounds[0], bottom=geo_bounds[1],
                right=geo_bounds[2], top=geo_bounds[3]
            )
            with rasterio.open(output_name, 'w',
                               height=dst_height, width=dst_width,
                               count=1,
                               dtype='uint8',
                               crs=crs,
                               transform=dst_transform) as dst:
                reproject(
                    source=dat_arr,
                    destination=rasterio.band(dst, 1),
                    src_transform=dat_prof['transform'],
                    src_crs=dat_prof['crs'],
                    dst_transform=dst_transform,
                    dst_crs=crs,
                    resampling=Resampling.nearest
                )

    print(f'Mask file saved to: {output_name}')
    return output_name


def main():
    parser = argparse.ArgumentParser(
        description='Generate a water mask file matched to a reference raster.',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
    %(prog)s reference.tif
    %(prog)s reference.tif -s esa_world_cover_2021
    %(prog)s reference.tif --source esa_world_cover_2021 --out-dir ./output
    %(prog)s reference.tif -o water_mask.tif
    %(prog)s --bbox -122.5 37.5 -122.0 38.0
    %(prog)s --bbox -122.5 37.5 -122.0 38.0 --crs utm
    %(prog)s --bbox -122.5 37.5 -122.0 38.0 --crs EPSG:32610
    %(prog)s reference.tif --bbox -122.5 37.5 -122.0 38.0

Available sources:
    esa_world_cover_2021  - ESA World Cover 2021 (default)
                            Water bodies (class 80) are masked as 0
        """
    )

    parser.add_argument(
        'ref_file',
        type=str,
        nargs='?',
        default=None,
        help='Reference raster file (e.g., unwrapped interferogram GeoTIFF)'
    )

    parser.add_argument(
        '-b', '--bbox',
        type=float,
        nargs=4,
        metavar=('WEST', 'SOUTH', 'EAST', 'NORTH'),
        help='Bounding box in geographic coordinates (lon/lat): west south east north'
    )

    parser.add_argument(
        '-s', '--source',
        type=str,
        default='esa_world_cover_2021',
        help='Land cover source name (default: esa_world_cover_2021)'
    )

    parser.add_argument(
        '--out-dir',
        type=str,
        default='./',
        help='Output directory (default: current directory)'
    )

    parser.add_argument(
        '-o', '--output',
        type=str,
        default=None,
        help='Output filename (default: {source}_mask.tif)'
    )

    parser.add_argument(
        '--crs',
        type=str,
        default='latlon',
        help="Output CRS: 'latlon' (EPSG:4326), 'utm' (auto-detect), or EPSG code (e.g., 'EPSG:32610'). Only used with --bbox without ref_file. (default: latlon)"
    )

    args = parser.parse_args()

    # Validate inputs
    if args.ref_file is None and args.bbox is None:
        parser.error("Must provide either ref_file or --bbox")

    if args.ref_file is not None and not Path(args.ref_file).exists():
        parser.error(f"Reference file not found: {args.ref_file}")

    # Generate water mask
    generate_watermask(
        ref_file=args.ref_file,
        source_name=args.source,
        out_dir=args.out_dir,
        output_name=args.output,
        bbox=args.bbox,
        output_crs=args.crs
    )


if __name__ == '__main__':
    main()
