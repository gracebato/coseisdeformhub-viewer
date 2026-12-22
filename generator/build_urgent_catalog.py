"""
Build the viewer's urgent-response catalog (catalog_urgent.json) and metadata_urgent/<event_id>/<dataset_id>/
metadata.json from the archive's precise-orbit queue (MANIFESTS/precise_queue/*.json, one entry per urgent
product in URGENT_RESPONSE/).

Same schema as catalog.json (build_catalog.py), so the page shows both sets with the same code, plus:

  event.production    {"status": "pending" | "available" | "not_planned", "note": str}
  dataset.orbits      {"pre": "precise" | "restituted", "post": ...}
  dataset.production  {"status": ..., "note": str, and when available: "event_id", "dataset_id", "url",
                       "same_pair"} -- the production dataset (catalog.json) of the same track that contains
                       this earthquake

Earthquakes in a product (contains_events, related_events, included_in): the archive's rule
(sequence_rules.py: origin between the pre- and post-event acquisitions, epicentre within reach of the
footprint), over the urgent catalog's events and the production catalog's earthquakes, plus the events
the product was made for. Recomputed from scratch on every build, so later earthquakes and USGS
revisions are picked up without hand edits. When a larger earthquake is inside an event's products,
the event gets sequence_role (its relation to that mainshock) and mainshock_id, and its related_events
relate to the mainshock (listed with the relation "mainshock").

Production status of a dataset: "available" when a production dataset of catalog.json on the same track
contains one of the urgent product's earthquakes (linked: the one that contains the event itself, else
the one of the largest earthquake inside); else
"pending" when the queue entry waits for a rerun;
else "not_planned" (no earthquake of the product meets the archive's criteria). An event is pending if any of
its datasets is, else available if any is, else not planned.

Event details (title, magnitude, depth, PAGER alert) are USGS's current values (cached in --usgs-cache).
Bounds and LOS statistics are read from the products in --archive.

While a dataset's product is unchanged, its metadata.json keeps its stats and the fields added by
generate_pngs_from_catalog.py (png_version, color_limits), as in build_catalog.py.

    pixi run python build_urgent_catalog.py --archive ARCHIVE_ROOT

ARCHIVE_ROOT is a local copy of the archive, laid out like COSEIS-ONE_STOP_SHOP/ on aria-share. USGS
requests honour SSL_CERT_FILE (set it behind a TLS-inspecting proxy). Needs h5py and numpy.
Single-layer indexes: build_layer_index.py --catalog ../catalog_urgent.json --out ../metadata_urgent
--mirror ARCHIVE_ROOT.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import ssl
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sequence_rules as rules  # noqa: E402
from archive_urls import ARCHIVE_URL_ROOT as URL_ROOT  # noqa: E402
from build_catalog import product_stats, write_json  # noqa: E402

HERE = Path(__file__).resolve().parent
USGS = "https://earthquake.usgs.gov/fdsnws/event/1/query?format=geojson&eventid={}"
CTX = ssl.create_default_context()
MIN_MAG, MAX_DEPTH_KM = 6.0, 40  # the archive's (historic) criteria, for the "not planned" note
SAT = {"S1A": "Sentinel-1A", "S1B": "Sentinel-1B", "S1C": "Sentinel-1C", "S1D": "Sentinel-1D"}


def usgs_event(eid: str, cache: dict[str, Any]) -> dict[str, Any]:
    if eid not in cache:
        req = urllib.request.Request(USGS.format(eid), headers={"User-Agent": "coseis-viewer-catalog"})
        with urllib.request.urlopen(req, timeout=60, context=CTX) as r:
            f = json.load(r)
        p, (lon, lat, depth) = f["properties"], f["geometry"]["coordinates"]
        cache[eid] = {"title": p["title"], "mag": p["mag"], "time_ms": p["time"], "alert": p["alert"],
                      "lat": lat, "lon": lon, "depth_km": round(depth), "url": p["url"]}
        time.sleep(0.3)
    return cache[eid]


def km(a: tuple[float, float], b: tuple[float, float]) -> float:
    (la1, lo1), (la2, lo2) = [(math.radians(x), math.radians(y)) for x, y in (a, b)]
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * 6371 * math.asin(math.sqrt(h))


def product_bbox(nc: Path) -> tuple[float, float, float, float]:
    """Footprint (lon0, lat0, lon1, lat1) from the product's productBoundingBox (WKT polygon)."""
    import h5py

    with h5py.File(nc, "r") as f:
        wkt = b"".join(f["productBoundingBox"][0]).decode()
    nums = [float(x) for x in re.sub(r"[A-Z()]", " ", wkt).replace(",", " ").split()]
    lons, lats = nums[0::2], nums[1::2]
    return min(lons), min(lats), max(lons), max(lats)


def quake(eid: str, cache: dict[str, Any]) -> dict[str, Any]:
    u = usgs_event(eid, cache)
    return {"mag": u["mag"], "time_ms": u["time_ms"], "lat": u["lat"], "lon": u["lon"]}


def orbits(files: list[str], post: str) -> dict[str, str]:
    """Orbit type of each date: an orbit file whose validity starts on the post-event date (or the day
    before) is the post-event scene's."""
    out = {}
    day = datetime.strptime(post, "%Y%m%d").date()
    for f in files:
        start = datetime.strptime(re.search(r"_V(\d{8})T", f).group(1), "%Y%m%d").date()
        side = "post" if 0 <= (day - start).days <= 1 else "pre"
        out[side] = "precise" if "POEORB" in f else "restituted"
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--viewer", type=Path, default=HERE.parent, help="viewer checkout (reads catalog.json)")
    ap.add_argument("--archive", required=True, type=Path, help="local copy of COSEIS-ONE_STOP_SHOP")
    ap.add_argument("--usgs-cache", type=Path, default=HERE / "data" / "usgs_cache.json")
    args = ap.parse_args()
    cache = json.loads(args.usgs_cache.read_text()) if args.usgs_cache.exists() else {}

    # Production datasets by (earthquake inside it, orbit letter, track number)
    production: dict[tuple[str, str, int], dict[str, Any]] = {}
    for ev in json.loads((args.viewer / "catalog.json").read_text())["events"]:
        for ds in ev["datasets"]:
            for q in ds.get("contains_events", [ev["event_id"]]):
                production.setdefault((q, ds["orbit_direction"][0].upper(), int(ds["track"])),
                                      {"event_id": ev["event_id"], "dataset_id": ds["dataset_id"], "url": ds["url"],
                                       "date_range": ds["date_range"]})

    entries = [json.loads(p.read_text()) for p in sorted((args.archive / "MANIFESTS" / "precise_queue").glob("*.json"))]

    # Candidate earthquakes: every urgent event, and the production catalog's earthquakes (its events and
    # their related earthquakes) dated within a day of some urgent product's window
    windows = {}
    for q in entries:
        p = q["job"]["job_parameters"]
        windows[q["urgent_product"]] = rules.window_ms(p["granules"], p["secondary_granules"])
    lo, hi = min(w[0] for w in windows.values()) - 864e5, max(w[1] for w in windows.values()) + 864e5
    ids = {e["event_id"] for q in entries for e in q["events"]}
    for ev in json.loads((args.viewer / "catalog.json").read_text())["events"]:
        for eid, day in [(ev["event_id"], ev["date"])] + [(r["event_id"], r["time"][:10])
                                                         for r in ev.get("related_events", [])]:
            t = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000
            if lo <= t <= hi and any(w[0] - 864e5 <= t <= w[1] + 864e5 for w in windows.values()):
                ids.add(eid)
    quakes = {eid: quake(eid, cache) for eid in sorted(ids)}
    events: dict[str, dict[str, Any]] = {}
    metadata: dict[tuple[str, str], dict[str, Any]] = {}
    for q in entries:
        rel_dir = q["urgent_product"]
        folder = rel_dir.split("/")[2]
        title, eid = folder.rsplit("_", 1)
        name = rel_dir.rsplit("/", 1)[1]
        nc = args.archive / rel_dir / f"{name}.nc"
        url = URL_ROOT + f"{rel_dir}/{name}.nc"
        letter, track = q["track"][0], int(q["track"].split("_")[1])
        post, pre = name.split("-tops-")[1][:17].split("_")
        ref = q["job"]["job_parameters"]["granules"][0][:3]
        sec = q["job"]["job_parameters"]["secondary_granules"][0][:3]
        direction = "ascending" if letter == "A" else "descending"
        ds_name = f"{direction.capitalize()} Track {track:03d}"
        made_for = [e["event_id"] for e in q["events"]]
        contained = rules.contained(quakes, windows[rel_dir], product_bbox(nc), made_for)
        assert eid in contained, (eid, name)
        # the production dataset that contains this event, else the one of the largest earthquake inside
        order = [eid] + sorted(contained, key=lambda c: (quakes[c]["mag"] or 0, quakes[c]["time_ms"]), reverse=True)
        hit = next((production[(c, letter, track)] for c in order if (c, letter, track) in production), None)
        if hit:
            same = hit["date_range"] == f"{post} - {pre}"
            prod = {"status": "available", **{k: hit[k] for k in ("event_id", "dataset_id", "url")}, "same_pair": same,
                    "note": "Same dates, precise orbits" if same
                    else f"Precise orbits, historic-mode pair {hit['date_range'].replace(' - ', ' / ')}"}
        elif q["status"] in ("pending", "failed"):
            prod = {"status": "pending", "note": "Waiting for precise orbits (about 3 weeks after the post-event image)"}
        elif q["status"] == "done":  # made, but not in catalog.json yet
            prod = {"status": "pending", "note": "Made; not in the Archive tab yet"}
        else:
            infos = [usgs_event(c, cache) for c in contained]
            if max(x["mag"] for x in infos) < MIN_MAG:
                why = f"below the archive's criteria (M {MIN_MAG:.1f} or larger)"
            elif min(x["depth_km"] for x in infos if x["mag"] >= MIN_MAG) > MAX_DEPTH_KM:
                why = f"deeper than the archive's criteria ({MAX_DEPTH_KM} km)"
            else:
                why = "no historic-mode pair on this track"
            prod = {"status": "not_planned", "note": f"Not planned: {why}"}

        u = usgs_event(eid, cache)
        ev = events.setdefault(eid, {
            "event_id": eid, "name": f"{datetime.fromtimestamp(u['time_ms'] / 1000, timezone.utc).year} {u['title']}",
            "magnitude": u["mag"], "date": datetime.fromtimestamp(u["time_ms"] / 1000, timezone.utc).strftime("%Y-%m-%d"),
            "location": u["title"], "epicenter": {"lat": u["lat"], "lon": u["lon"]}, "bounds": None, "datasets": [],
            "metadata": {"depth_km": u["depth_km"], "usgs_event_url": u["url"], "pager_alert": u["alert"]},
            "has_model": False, "folder": f"URGENT_RESPONSE/{rel_dir.split('/')[1]}/{folder}", "_related": {}})
        did = f"{title}-{letter}{track:03d}"
        assert all(d["dataset_id"] != did for d in ev["datasets"]), did
        ds = {"dataset_id": did, "name": ds_name, "url": url, "satellite": f"{SAT[ref]}_{SAT[sec]}",
              "track": f"{track:03d}", "orbit_direction": direction, "date_range": f"{post} - {pre}",
              "description": ds_name, "product": name, "orbits": orbits(q["urgent_orbits"], post), "production": prod}
        if contained != [eid]:
            ds["contains_events"] = contained
        for c in contained:
            if c != eid:
                ev["_related"][c] = True
        stats, bounds = product_stats(nc)
        metadata[(eid, did)] = {"event_id": eid, "job_id": did, "event_title": u["title"], "orbit": direction,
                                "track": ds["track"], "nc_url": url, "stats": stats, "bounds": bounds}
        ev["datasets"].append(ds)

    rank = {"pending": 0, "available": 1, "not_planned": 2}
    notes = {"pending": "Pending: made once precise orbits exist, about 3 weeks after each post-event image",
             "available": "Available in the Archive tab", "not_planned": None}
    out = []
    for eid, ev in events.items():
        main_q = usgs_event(eid, cache)
        members = [eid, *ev.pop("_related")]
        main = rules.mainshock(members, quakes)
        if main != eid:  # a larger earthquake is inside this event's products
            ev["sequence_role"] = rules.relation(quakes[eid], quakes[main])
            ev["mainshock_id"] = main
        related = []
        for c in members[1:]:
            r = usgs_event(c, cache)
            relation = "mainshock" if c == main else rules.relation(quakes[c], quakes[main])
            related.append({"event_id": c, "name": r["title"], "magnitude": r["mag"],
                            "time": datetime.fromtimestamp(r["time_ms"] / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
                            "relation": relation, "hours_from_mainshock": round((r["time_ms"] - main_q["time_ms"]) / 3.6e6, 1),
                            "distance_km": round(km((r["lat"], r["lon"]), (main_q["lat"], main_q["lon"]))),
                            "epicenter": {"lat": r["lat"], "lon": r["lon"]}, "depth_km": r["depth_km"],
                            "usgs_event_url": r["url"], "has_own_entry": c in events})
        if related:
            ev["related_events"] = sorted(related, key=lambda r: r["hours_from_mainshock"])
        ev["datasets"].sort(key=lambda d: (d["orbit_direction"], d["track"]))
        status = min((d["production"]["status"] for d in ev["datasets"]), key=rank.get)
        ev["production"] = {"status": status, "note": notes[status] or ev["datasets"][0]["production"]["note"]}
        bs = [metadata[(eid, d["dataset_id"])]["bounds"] for d in ev["datasets"]]
        ev["bounds"] = {"lon_min": min(b["lon_min"] for b in bs), "lon_max": max(b["lon_max"] for b in bs),
                        "lat_min": min(b["lat_min"] for b in bs), "lat_max": max(b["lat_max"] for b in bs)}
        out.append(ev)
    for ev in out:  # an event that is also inside another event's products (as build_catalog.py)
        for r in ev.get("related_events", []):
            if r["has_own_entry"]:
                n = sum(r["event_id"] in d.get("contains_events", []) for d in ev["datasets"])
                events[r["event_id"]].setdefault("included_in", []).append(
                    {"event_id": ev["event_id"], "name": ev["location"], "relation": r["relation"], "datasets": n})
    out.sort(key=lambda ev: ev["date"])
    args.usgs_cache.parent.mkdir(parents=True, exist_ok=True)
    args.usgs_cache.write_text(json.dumps(cache, indent=1))

    counts = {s: sum(d["production"]["status"] == s for ev in out for d in ev["datasets"]) for s in rank}
    write_json(args.viewer / "catalog_urgent.json", {
        "events": out, "total_events": len(out), "total_datasets": sum(len(ev["datasets"]) for ev in out),
        "production_counts": counts})
    meta_root = args.viewer / "metadata_urgent"
    for p in meta_root.glob("*/*"):
        if (p.parent.name, p.name) not in metadata:
            shutil.rmtree(p)
    for (eid, did), m in metadata.items():
        path = meta_root / eid / did / "metadata.json"
        old = json.loads(path.read_text()) if path.exists() else {}
        if old.get("nc_url") == m["nc_url"]:  # same product: keep its stats and the PNG generator's fields
            m = {**old, **m, "stats": old.get("stats", m["stats"])}
        write_json(path, m)
    print(f"{len(out)} events, {len(metadata)} datasets; production {counts}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
