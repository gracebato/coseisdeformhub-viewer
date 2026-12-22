"""
Build the viewer's catalog.json and metadata/<event_id>/<dataset_id>/metadata.json from the COSEIS SAR
catalogue (earthquake_info_*.json, made by coseis-sar). Events without products of their own (stubs
pointing to their mainshock) are left out, and so are the datasets listed in excluded_jobs.json. The
STAC catalog is rebuilt from the result by generate_stac_catalog.py.

Earthquake sequences: an event whose products also contain other earthquakes lists them in
related_events (doublet partner, foreshock or aftershock, relative to this event), and each of its
datasets lists in contains_events the event ids its interferogram contains. An event that has
products of its own and is also inside another event's products lists that event in included_in.

A dataset is a job of the catalogue (dataset_id = its job name). Its metadata.json is kept when its
product is unchanged (only nc_url follows the catalogue; fields added by generate_pngs_from_catalog.py,
such as png_version and color_limits, are kept too), or copied when the same product was listed under
another dataset. For a new product, bounds (the product grid's extent, which the viewer uses to place
the overlay) and LOS displacement statistics are read from a local copy of the archive: --mirror, a
folder laid out like COSEIS-ONE_STOP_SHOP/ on aria-share (archive_urls.py). --changed NAME
(repeatable) marks a product file whose content changed under the same name (an ESD rerun), so it is
always read.

    pixi run python build_catalog.py --catalogue earthquake_info_<...>.json --mirror ARCHIVE_ROOT

Needs h5py and numpy.
"""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path
from typing import Any

import h5py
import numpy as np

from archive_urls import ARCHIVE_URL_ROOT as URL_ROOT

HERE = Path(__file__).resolve().parent
REPO = HERE.parent


def write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2))


def product_stats(path: Path) -> tuple[dict[str, float], dict[str, float]]:
    """LOS displacement statistics (valid pixels: finite and not the fill value 0) and grid extent."""
    with h5py.File(path, "r") as f:
        g = f["science/grids/data"]
        los = g["losDisplacement"][()]
        lat, lon = g["latitude"][()], g["longitude"][()]
    v = los[np.isfinite(los) & (los != 0)].astype(np.float64)
    stats = {"min": float(v.min()), "max": float(v.max()), "mean": float(v.mean()), "std": float(v.std())}
    bounds = {"lon_min": float(lon.min()), "lon_max": float(lon.max()),
              "lat_min": float(lat.min()), "lat_max": float(lat.max())}
    return stats, bounds


def dataset(job: dict[str, Any]) -> dict[str, Any]:
    orbit = job["orbit"]
    name = f"{orbit.capitalize()} Track {job['track']}"
    post, pre = job["downloads"]["product_nc_url"].rsplit("/", 1)[1].split("-tops-")[1][:17].split("_")
    return {"dataset_id": job["original_job_name"], "name": name, "url": job["downloads"]["product_nc_url"],
            "satellite": f"{job['reference_satellite']}_{job['secondary_satellite']}", "track": job["track"],
            "orbit_direction": orbit, "date_range": f"{post} - {pre}", "description": name}


def related_events(e: dict[str, Any], by_id: dict[str, dict[str, Any]], listed: set[str]) -> list[dict[str, Any]]:
    """The other earthquakes inside this event's products (doublet partners, foreshocks, aftershocks)."""
    out = []
    for r in e.get("related_events", []):
        epi = by_id[r["eventid"]]["epicenter"]
        rel = {"event_id": r["eventid"], "name": r["title"], "magnitude": r["magnitude"], "time": r["time"],
               "relation": r["relation"], "hours_from_mainshock": r["hours_from_mainshock"],
               "distance_km": r["epicentre_distance_km"], "epicenter": {"lat": epi["latitude"], "lon": epi["longitude"]},
               "depth_km": epi["depth_km"], "usgs_event_url": epi["usgs_event_url"], "has_own_entry": r["eventid"] in listed}
        if r.get("review_note"):
            rel["note"] = r["review_note"]
        out.append(rel)
    return sorted(out, key=lambda r: r["hours_from_mainshock"])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--catalogue", required=True, type=Path)
    ap.add_argument("--mirror", required=True, type=Path)
    ap.add_argument("--changed", action="append", default=[], help="product .nc name changed in place")
    args = ap.parse_args()
    excluded = json.loads((HERE / "excluded_jobs.json").read_text())
    existing: dict[tuple[str, str], dict[str, Any]] = {}  # metadata.json by (event, dataset)
    by_product: dict[str, dict[str, Any]] = {}  # and by product file name
    for p in sorted((REPO / "metadata").glob("*/*/metadata.json")):
        m = json.loads(p.read_text())
        existing[(p.parent.parent.name, p.parent.name)] = m
        by_product.setdefault(m["nc_url"].rsplit("/", 1)[1], m)

    catalogue = json.loads(args.catalogue.read_text())
    by_id = {e["epicenter"]["eventid"]: e for e in catalogue}
    jobs_of = {eid: [j for j in e.get("jobs", []) if j["original_job_name"] not in excluded] for eid, e in by_id.items()}
    listed = {eid for eid, jobs in jobs_of.items() if jobs}
    included_in: dict[str, list[dict[str, Any]]] = {}  # listed event -> the events whose products also contain it
    for eid in listed:
        for r in by_id[eid].get("related_events", []):
            if r["eventid"] in listed:
                n = sum(any(c["eventid"] == r["eventid"] for c in j["contributing_events"]) for j in jobs_of[eid])
                included_in.setdefault(r["eventid"], []).append(
                    {"event_id": eid, "name": by_id[eid]["title"], "relation": r["relation"], "datasets": n})

    events, metadata, counts = [], {}, {"kept": 0, "copied": 0, "read": 0}
    for e in catalogue:
        jobs = jobs_of[e["epicenter"]["eventid"]]
        if not jobs:
            continue
        epi = e["epicenter"]
        ev = {"event_id": epi["eventid"], "name": f"{e['time'][:4]} {e['title']}", "magnitude": epi["magnitude"],
              "date": e["time"][:10], "location": e["title"], "epicenter": {"lat": epi["latitude"], "lon": epi["longitude"]},
              "bounds": None, "datasets": [], "metadata": {"depth_km": epi["depth_km"], "usgs_event_url": epi["usgs_event_url"],
                                                           "pager_alert": epi["pager_alert"]}, "has_model": False}
        related = related_events(e, by_id, listed)
        if related:
            ev["related_events"] = related
        if epi["eventid"] in included_in:
            ev["included_in"] = included_in[epi["eventid"]]
        for job in sorted(jobs, key=lambda j: (j["orbit"], j["track"])):
            ds = dataset(job)
            if related:
                ds["contains_events"] = [c["eventid"] for c in job["contributing_events"]]
            product = ds["url"].rsplit("/", 1)[1]
            mine = existing.get((ev["event_id"], ds["dataset_id"]))
            old = by_product.get(product)
            if product in args.changed:
                counts["read"] += 1
                stats, bounds = product_stats(args.mirror / ds["url"].replace(URL_ROOT, ""))
            elif mine and mine["nc_url"].rsplit("/", 1)[1] == product:
                counts["kept"] += 1
                stats, bounds = mine["stats"], mine["bounds"]
            elif old:
                counts["copied"] += 1
                stats, bounds = old["stats"], old["bounds"]
            else:
                counts["read"] += 1
                stats, bounds = product_stats(args.mirror / ds["url"].replace(URL_ROOT, ""))
            m = {"event_id": ev["event_id"], "job_id": ds["dataset_id"], "event_title": e["title"],
                 "orbit": ds["orbit_direction"], "track": ds["track"], "nc_url": ds["url"], "stats": stats,
                 "bounds": bounds}
            if mine and mine["nc_url"].rsplit("/", 1)[1] == product and product not in args.changed:
                m = {**mine, **m}  # same image: keep the PNG generator's fields (png_version, color_limits)
            metadata[(ev["event_id"], ds["dataset_id"])] = m
            ev["datasets"].append(ds)
        bs = [metadata[(ev["event_id"], d["dataset_id"])]["bounds"] for d in ev["datasets"]]
        ev["bounds"] = {"lon_min": min(b["lon_min"] for b in bs), "lon_max": max(b["lon_max"] for b in bs),
                        "lat_min": min(b["lat_min"] for b in bs), "lat_max": max(b["lat_max"] for b in bs)}
        events.append(ev)
    events.sort(key=lambda ev: ev["date"])

    write_json(REPO / "catalog.json", {"events": events, "total_events": len(events),
                                       "total_datasets": sum(len(ev["datasets"]) for ev in events)})
    for p in (REPO / "metadata").glob("*/*"):  # datasets no longer listed
        if (p.parent.name, p.name) not in metadata:
            shutil.rmtree(p)
    for p in (REPO / "metadata").glob("*"):
        if p.is_dir() and not any(p.iterdir()):
            p.rmdir()
    for (eid, did), m in metadata.items():
        write_json(REPO / "metadata" / eid / did / "metadata.json", m)

    print(f"{len(events)} events, {len(metadata)} datasets; metadata.json kept {counts['kept']}, "
          f"copied from another dataset of the same product {counts['copied']}, read from the product {counts['read']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
