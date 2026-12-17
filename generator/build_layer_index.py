"""
Build the per-dataset layer index the viewer uses to download single layers of a COSEIS netCDF.

For every gridded layer of a product (a dataset with latitude/longitude or y/x dimension scales),
the index records its type, fill value, grid (geotransform and EPSG code), the HDF5 filter pipeline
and where its bytes are in the file: one byte range for a contiguous layer, or the byte range of
every chunk. The browser then fetches only that layer's bytes with HTTP range requests and writes a
Cloud-Optimized GeoTIFF (assets/layer_download.js). Nothing else needs hosting. A 3-D layer (the
imaging geometry and solid earth tide cubes: height x latitude x longitude) becomes one band per
height, as GDAL reads it; the index records the heights. The product's bounding box
(productBoundingBox, a WKT polygon) is stored in the index as a GeoJSON geometry ("footprint").

The index is read from a local copy of each product that must be byte-identical to the hosted file
(--mirror: a copy of the archive laid out like COSEIS-ONE_STOP_SHOP/ on aria-share). A short "probe" (offset, length, SHA-256 of the first stored bytes of each
layer) lets the viewer detect a stale index after a product is replaced or repacked, and then fall
back to the full netCDF.

Writes metadata/<event_id>/<dataset_id>/layers.json next to the existing metadata.json. Rebuild it
whenever a product file is replaced (for example by a repack or a sign change), even under the same
name.

    pixi run python build_layer_index.py --mirror ARCHIVE_ROOT [--catalog ../catalog.json]
        [--out ../metadata] [--only DATASET_ID ...]

Needs h5py.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

import h5py
import numpy as np

from archive_urls import ARCHIVE_DIR_NAME

REPO = Path(__file__).resolve().parents[1]
URL_ROOT = f"/{ARCHIVE_DIR_NAME}/"
PROBE_BYTES = 4096
FILTERS = {1: "deflate", 2: "shuffle", 3: "fletcher32"}  # what layer_download.js can undo
LABELS = {
    "losDisplacement": "LOS displacement",
    "unwrappedPhase": "Unwrapped phase",
    "coherence": "Coherence",
    "unfilteredCoherence": "Unfiltered coherence",
    "amplitude": "Amplitude",
    "connectedComponents": "Connected components",
    "rangePixelOffsets": "Range offsets",
    "azimuthPixelOffsets": "Azimuth offsets",
    "denseOffsetsSNR": "Offset SNR",
    "ionosphere": "Ionosphere (coarse grid)",
    "ionosphereBurstRamps": "Ionosphere burst ramps",
    "solidEarthTide_reference": "Solid earth tide, reference",
    "solidEarthTide_secondary": "Solid earth tide, secondary",
    "incidenceAngle": "Incidence angle",
    "lookAngle": "Look angle",
    "azimuthAngle": "Azimuth angle",
    "perpendicularBaseline": "Perpendicular baseline",
    "parallelBaseline": "Parallel baseline",
}
ORDER = list(LABELS)
# Units of layers whose netCDF variable has no units attribute: the burst ramps are an ionospheric phase
# correction, in radians like the ionosphere layer.
UNITS_MISSING = {"ionosphereBurstRamps": "rad"}


def text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def epsg_of(ds: h5py.Dataset) -> int | None:
    """EPSG code of a layer's grid_mapping variable (the last AUTHORITY/ID in its WKT)."""
    name = text(ds.attrs.get("grid_mapping", ""))
    if not name:
        return None
    crs = ds.parent.get(name)
    if crs is None:
        return None
    if text(crs.attrs.get("grid_mapping_name", "")) == "latitude_longitude":
        return 4326
    for key in ("crs_wkt", "spatial_ref"):
        found = re.findall(r'(?:AUTHORITY|ID)\["EPSG",\s*"?(\d+)"?\]', text(crs.attrs.get(key, "")))
        if found:
            return int(found[-1])
    return None


def geotransform(ds: h5py.Dataset) -> list[float] | None:
    """GDAL geotransform from the 1-D coordinate scales of the layer's last two dimensions (cell centres)."""
    try:
        ys, xs = ds.dims[ds.ndim - 2].values()[0][()], ds.dims[ds.ndim - 1].values()[0][()]
    except (IndexError, KeyError):
        return None
    if ys.ndim != 1 or xs.ndim != 1 or len(ys) < 2 or len(xs) < 2:
        return None
    dx = (xs[-1] - xs[0]) / (len(xs) - 1)
    dy = (ys[-1] - ys[0]) / (len(ys) - 1)
    return [float(xs[0] - dx / 2), float(dx), 0.0, float(ys[0] - dy / 2), 0.0, float(dy)]


def probe(path: Path, offset: int, size: int) -> dict:
    n = min(PROBE_BYTES, size)
    with open(path, "rb") as fh:
        fh.seek(offset)
        return {"offset": offset, "length": n, "sha256": hashlib.sha256(fh.read(n)).hexdigest()}


def band_scale(ds: h5py.Dataset) -> dict | None:
    """The first dimension of a 3-D layer (heights): its name, values and units."""
    try:
        scale = ds.dims[0].values()[0]
    except (IndexError, KeyError):
        return None
    values = scale[()]
    if values.ndim != 1 or len(values) != ds.shape[0]:
        return None
    return {"name": scale.name.rsplit("/", 1)[-1], "values": [float(v) for v in values],
            "units": text(scale.attrs.get("units", ""))}


def footprint(f: h5py.File) -> dict | None:
    """productBoundingBox (a WKT POLYGON in longitude/latitude) as a GeoJSON geometry."""
    box = f.get("productBoundingBox")
    if box is None:
        return None
    wkt = box[()].tobytes().decode("ascii").rstrip("\0 ").strip()
    if not wkt.upper().startswith("POLYGON"):
        return None
    rings = [[[float(v) for v in point.split()] for point in ring.split(",")]
             for ring in re.findall(r"\(([^()]*)\)", wkt)]
    if not rings or any(len(r) < 4 or any(len(p) != 2 for p in r) for r in rings):
        return None
    return {"type": "Polygon", "coordinates": rings}


def layer_entry(path: Path, name: str, ds: h5py.Dataset) -> dict | None:
    gt = geotransform(ds)
    epsg = epsg_of(ds)
    if ds.ndim not in (2, 3) or gt is None or epsg is None or ds.dtype.kind not in "fiu":
        return None
    bands = band_scale(ds) if ds.ndim == 3 else None
    if ds.ndim == 3 and bands is None:
        return None
    plist = ds.id.get_create_plist()
    pipeline = [plist.get_filter(i)[0] for i in range(plist.get_nfilters())]
    if any(code not in FILTERS for code in pipeline):
        return None  # e.g. szip or zstd: not offered
    scale = float(np.asarray(ds.attrs.get("scale_factor", 1.0)).ravel()[0])
    add = float(np.asarray(ds.attrs.get("add_offset", 0.0)).ravel()[0])
    if scale != 1.0 or add != 0.0:
        return None  # packed values: not offered (none in COSEIS products)
    fill = ds.attrs.get("_FillValue")
    fill = None if fill is None else float(np.asarray(fill).ravel()[0])
    base = name.rsplit("/", 1)[-1]
    entry = {
        "name": base,
        "label": LABELS.get(base, text(ds.attrs.get("long_name", base))),
        "path": "/" + name,
        "description": text(ds.attrs.get("description", "")),
        "units": text(ds.attrs.get("units", "")) or UNITS_MISSING.get(base, ""),
        "dtype": ds.dtype.str,
        "fill": None if fill is None or np.isnan(fill) else fill,
        "fill_is_nan": fill is not None and bool(np.isnan(fill)),
        "shape": list(ds.shape),
        "geotransform": gt,
        **({"bands": bands} if bands else {}),
        "epsg": epsg,
        "filters": [FILTERS[c] for c in pipeline],
        "bytes": int(ds.id.get_storage_size()),
    }
    if ds.chunks is None:
        offset = ds.id.get_offset()
        if offset is None:
            return None  # never written
        entry.update(storage="contiguous", offset=int(offset), probe=probe(path, offset, entry["bytes"]))
    else:
        info = [ds.id.get_chunk_info(i) for i in range(ds.id.get_num_chunks())]
        if not info:
            return None
        entry.update(storage="chunked", chunks=list(ds.chunks),
                     index=[[*map(int, c.chunk_offset), int(c.byte_offset), int(c.size), int(c.filter_mask)]
                            for c in info],
                     probe=probe(path, info[0].byte_offset, info[0].size))
    return entry


def build(path: Path, url: str) -> dict:
    layers = []
    with h5py.File(path, "r") as f:
        def visit(name: str, obj: Any) -> None:
            if (isinstance(obj, h5py.Dataset) and obj.ndim in (2, 3) and min(obj.shape[-2:]) > 1
                    and obj.size > 1000):
                entry = layer_entry(path, name, obj)
                if entry:
                    layers.append(entry)
        f.visititems(visit)
        box = footprint(f)
    # Layers with the same name (the reference and secondary tides) get their parent group's name.
    names = [e["name"] for e in layers]
    for e in layers:
        if names.count(e["name"]) > 1:
            e["name"] = f"{e['name']}_{e['path'].rsplit('/', 2)[-2]}"
            e["label"] = LABELS.get(e["name"], e["name"])
    layers.sort(key=lambda e: (ORDER.index(e["name"]) if e["name"] in ORDER else len(ORDER), e["name"]))
    index = {"url": url, "file_bytes": path.stat().st_size, "layers": layers}
    if box:
        index["footprint"] = box
    return index


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--mirror", required=True, type=Path, help="local copy of COSEIS-ONE_STOP_SHOP")
    ap.add_argument("--catalog", type=Path, default=REPO / "catalog.json")
    ap.add_argument("--out", type=Path, default=REPO / "metadata")
    ap.add_argument("--only", nargs="*", help="dataset_ids to index (default: all)")
    args = ap.parse_args()
    events = json.loads(args.catalog.read_text())["events"]
    done = missing = 0
    for ev in events:
        for ds in ev["datasets"]:
            if args.only and ds["dataset_id"] not in args.only:
                continue
            url = ds.get("url", "#")
            if URL_ROOT not in url:
                continue
            local = args.mirror / url.split(URL_ROOT, 1)[1]
            if not local.exists():
                print(f"missing locally: {local}", file=sys.stderr)
                missing += 1
                continue
            out = args.out / ev["event_id"] / ds["dataset_id"] / "layers.json"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(build(local, url), separators=(",", ":")) + "\n")
            done += 1
    print(f"{done} layer indexes written, {missing} products missing locally")


if __name__ == "__main__":
    main()
