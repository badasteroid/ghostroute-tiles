#!/usr/bin/env python3
"""
slice_tiles.py — partition ONE consistent Valhalla build into download packs.

TILE-PACK-CONSISTENCY-FIX (docs/design/TILE-PACK-CONSISTENCY-FIX.md): the old
pipeline built each state from its own Geofabrik extract, so geographically-
shared tiles (esp. level-0 highway tiles) differed between packs; merging them
on-device produced "DirectedEdge index out of bounds". The fix builds the graph
ONCE over a combined extract, then slices the resulting tile FILES into packs so
every pack ships byte-identical copies of any shared tile.

Packaging:
  - base pack  = ALL level-0 (highway) + level-1 (arterial) tiles, installed once.
  - <state>    = the level-2 (local) tiles whose 0.25deg cells intersect the
                 state's (padded) bbox.

Grid math is locked to the vendored Valhalla 3.7.0 engine (levels + FileSuffix
unchanged from 3.6.x tilehierarchy.cc/graphtile.cc); see test_slice_tiles.py. Tile membership is PURE
GEOMETRY (computed from bboxes), never "what a per-state build happened to emit".
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys

# World bounds + per-level tile size (degrees), from Valhalla TileHierarchy::levels().
_WORLD_MIN_LON, _WORLD_MIN_LAT = -180.0, -90.0
_WORLD_MAX_LON, _WORLD_MAX_LAT = 180.0, 90.0
_SIZE = {0: 4.0, 1: 1.0, 2: 0.25}  # L0 highway, L1 arterial, L2 local
BASE_LEVELS = (0, 1)   # shipped once in the base pack
STATE_LEVEL = 2        # per-state local tiles

# The whole-US base (all L0+L1) is ~2.8 GB — over GitHub's 2 GB per-asset Release
# limit. Split it into longitude-ordered bands (base-0 = west, base-1 = east, …),
# each tar kept under this cap. 1.9 GB leaves headroom for tar overhead under 2 GB.
DEFAULT_BAND_MAX_BYTES = 1_900_000_000


def _size(level: int) -> float:
    return _SIZE[level]


def ncolumns(level: int) -> int:
    return int(round((_WORLD_MAX_LON - _WORLD_MIN_LON) / _size(level)))


def nrows(level: int) -> int:
    return int(round((_WORLD_MAX_LAT - _WORLD_MIN_LAT) / _size(level)))


def _col(level: int, lon: float) -> int:
    c = int((lon - _WORLD_MIN_LON) / _size(level))  # truncation = floor (lon+180 >= 0)
    return max(0, min(ncolumns(level) - 1, c))


def _row(level: int, lat: float) -> int:
    r = int((lat - _WORLD_MIN_LAT) / _size(level))
    return max(0, min(nrows(level) - 1, r))


def tile_id(level: int, lat: float, lon: float) -> int:
    """GraphId tileid for a point — Row*ncolumns + Col (Valhalla Tiles::TileId)."""
    return _row(level, lat) * ncolumns(level) + _col(level, lon)


def _max_id(level: int) -> int:
    return ncolumns(level) * nrows(level) - 1


def tile_path(level: int, tid: int) -> str:
    """Relative tile path, e.g. (0, 2720) -> '0/002/720.gph' (Valhalla FileSuffix):
    zero-pad the id to a multiple-of-3 width set by the level's max-id digits,
    then group by 3 and join with '/'."""
    digits = len(str(_max_id(level)))               # floor(log10(max_id)) + 1
    width = digits + ((3 - digits % 3) % 3)          # round up to a multiple of 3
    s = str(tid).zfill(width)
    groups = [s[i:i + 3] for i in range(0, len(s), 3)]
    return f"{level}/" + "/".join(groups) + ".gph"


# ── Inverse grid math (path -> cell bbox) ──────────────────────────────────────
# Used to DERIVE a pack's geographic bbox from the tile files it actually
# contains — ground truth for catalog regeneration (e.g. a base pack's bbox is
# the union of its L0/L1 cells), so we never guess/assume a pack's extent.

def parse_tile_path(rel: str) -> tuple[int, int] | None:
    """Inverse of tile_path: 'L/aaa/bbb.gph' -> (level, tileid). None if not a tile."""
    rel = rel.strip().lstrip("./")
    if not rel.endswith(".gph"):
        return None
    parts = rel[:-4].split("/")  # strip '.gph'
    if len(parts) < 2:
        return None
    try:
        level = int(parts[0])
        tid = int("".join(parts[1:]))  # the zero-padded, 3-grouped digits ARE the id
    except ValueError:
        return None
    if level not in _SIZE:
        return None
    return level, tid


def cell_bounds(level: int, tid: int) -> tuple[float, float, float, float]:
    """(swLat, swLon, neLat, neLon) of one tile cell — inverse of _row/_col."""
    nc = ncolumns(level)
    sz = _size(level)
    row, col = divmod(tid, nc)
    sw_lon = _WORLD_MIN_LON + col * sz
    sw_lat = _WORLD_MIN_LAT + row * sz
    return (sw_lat, sw_lon, sw_lat + sz, sw_lon + sz)


def bbox_for_paths(paths) -> dict | None:
    """Union bbox {swLat,swLon,neLat,neLon} over an iterable of tile paths.
    None if no path parses (so the caller can fail loudly instead of shipping a
    bogus bbox)."""
    got = False
    sw_lat = sw_lon = float("inf")
    ne_lat = ne_lon = float("-inf")
    for rel in paths:
        pt = parse_tile_path(rel)
        if pt is None:
            continue
        a, b, c, d = cell_bounds(*pt)
        sw_lat = min(sw_lat, a); sw_lon = min(sw_lon, b)
        ne_lat = max(ne_lat, c); ne_lon = max(ne_lon, d)
        got = True
    if not got:
        return None
    return {"swLat": sw_lat, "swLon": sw_lon, "neLat": ne_lat, "neLon": ne_lon}


def tiles_for_bbox(level: int, sw_lat: float, sw_lon: float, ne_lat: float, ne_lon: float) -> set[int]:
    """All tile-ids at `level` whose cells intersect the bbox (inclusive)."""
    nc = ncolumns(level)
    c0, c1 = _col(level, sw_lon), _col(level, ne_lon)
    r0, r1 = _row(level, sw_lat), _row(level, ne_lat)
    return {r * nc + c for r in range(r0, r1 + 1) for c in range(c0, c1 + 1)}


# ── Slicing driver ───────────────────────────────────────────────────────────

def _existing(tiles_dir: str, rel_paths: set[str]) -> list[str]:
    """Keep only paths that actually exist in the build (ocean/no-data cells produce no tile)."""
    return sorted(p for p in rel_paths if os.path.isfile(os.path.join(tiles_dir, p)))


def base_pack_paths(tiles_dir: str) -> list[str]:
    """Every level-0 + level-1 .gph file in the single build (the shared base)."""
    out: list[str] = []
    for level in BASE_LEVELS:
        root = os.path.join(tiles_dir, str(level))
        for dirpath, _dirs, files in os.walk(root):
            for f in files:
                if f.endswith(".gph"):
                    out.append(os.path.relpath(os.path.join(dirpath, f), tiles_dir))
    return sorted(out)


def state_pack_paths(tiles_dir: str, bbox: dict, pad_deg: float = 0.0) -> list[str]:
    """Level-2 tiles intersecting the padded state bbox that exist in the build."""
    ids = tiles_for_bbox(
        STATE_LEVEL,
        bbox["swLat"] - pad_deg, bbox["swLon"] - pad_deg,
        bbox["neLat"] + pad_deg, bbox["neLon"] + pad_deg,
    )
    return _existing(tiles_dir, {tile_path(STATE_LEVEL, t) for t in ids})


def _copy(tiles_dir: str, rels: list[str], dest_root: str) -> int:
    for rel in rels:
        dst = os.path.join(dest_root, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(os.path.join(tiles_dir, rel), dst)
    return len(rels)


def slice_build(
    tiles_dir: str,
    states: list[dict],
    out_dir: str,
    pad_deg: float = 0.0,
    base_id: str = "base",
) -> dict:
    """Slice one (regional) build into out_dir/<base_id>/ + out_dir/<state>/.
    `base_id` is e.g. 'base-southcentral' so each region's shared L0+L1 pack has a
    distinct id — different regions' bases collide at the seam and must NOT be
    installed together (the app selects the base by location)."""
    manifest: dict = {"base": {}, "states": {}}
    base = base_pack_paths(tiles_dir)
    n = _copy(tiles_dir, base, os.path.join(out_dir, base_id))
    manifest["base"] = {"id": base_id, "levels": list(BASE_LEVELS), "tileCount": n}
    for s in states:
        rels = state_pack_paths(tiles_dir, s["bbox"], pad_deg)
        n = _copy(tiles_dir, rels, os.path.join(out_dir, s["id"]))
        manifest["states"][s["id"]] = {"level": STATE_LEVEL, "tileCount": n}
    return manifest


def band_split(base_dir: str, max_bytes: int = DEFAULT_BAND_MAX_BYTES) -> list[dict]:
    """Split a single base pack dir (all L0+L1) IN PLACE into longitude-ordered bands
    base-0, base-1, … each tar-safe under `max_bytes`, so every base asset clears
    GitHub's 2 GB Release cap (a national base is ~2.8 GB and cannot ship as one).

    Tiles are assigned to exactly ONE band (disjoint, complete) in west→east order;
    each band's bbox is the union of its tiles. The app (routingTilePackService
    `baseSelected`) installs whichever band(s) cover the route by bbox, so the only
    invariants that matter are: disjoint + complete + each band < 2 GB + bboxes that
    bound their tiles. The unsplit dir is removed; bands are written as siblings.

    Returns a per-band manifest [{id, bbox, tileCount, sizeBytes}] (mirrors the
    proven base_bands.json the local national build emitted)."""
    tiles: list[tuple[float, str, int]] = []  # (centroid_lon, rel_path, size_bytes)
    for level in BASE_LEVELS:
        root = os.path.join(base_dir, str(level))
        if not os.path.isdir(root):
            continue
        for dirpath, _dirs, files in os.walk(root):
            for f in files:
                if not f.endswith(".gph"):
                    continue
                full = os.path.join(dirpath, f)
                rel = os.path.relpath(full, base_dir)
                pt = parse_tile_path(rel)
                if pt is None:
                    continue
                _a, sw_lon, _c, ne_lon = cell_bounds(*pt)
                tiles.append(((sw_lon + ne_lon) / 2.0, rel, os.path.getsize(full)))
    if not tiles:
        raise SystemExit(f"band_split: no L0/L1 tiles under {base_dir}")
    # Stable west→east order (tie-break on path) so the split is deterministic.
    tiles.sort(key=lambda t: (t[0], t[1]))
    parent = os.path.dirname(os.path.abspath(base_dir))
    bands: list[dict] = []
    cur_paths: list[str] = []
    cur_bytes = 0

    def _flush() -> None:
        nonlocal cur_paths, cur_bytes
        if not cur_paths:
            return
        bid = f"base-{len(bands)}"
        dest = os.path.join(parent, bid)
        for rel in cur_paths:
            dst = os.path.join(dest, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.move(os.path.join(base_dir, rel), dst)
        bands.append({
            "id": bid,
            "bbox": bbox_for_paths(cur_paths),
            "tileCount": len(cur_paths),
            "sizeBytes": cur_bytes,
        })
        cur_paths = []
        cur_bytes = 0

    for _clon, rel, sz in tiles:
        if cur_bytes + sz > max_bytes and cur_paths:
            _flush()
        cur_paths.append(rel)
        cur_bytes += sz
    _flush()
    shutil.rmtree(base_dir)  # the unsplit base has been redistributed into bands
    return bands


# ── Consistency guard (the permanent regression check) ─────────────────────────

def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_consistency(out_dir: str) -> list[str]:
    """Return a list of violations (empty = OK):
      (a) any tile path present in >1 pack whose bytes are NOT identical, and
      (b) any state pack containing a level-0/1 path (base-split invariant)."""
    violations: list[str] = []
    packs = [d for d in sorted(os.listdir(out_dir)) if os.path.isdir(os.path.join(out_dir, d))]
    seen: dict[str, tuple[str, str]] = {}  # rel -> (pack, sha)
    for pack in packs:
        root = os.path.join(out_dir, pack)
        for dirpath, _dirs, files in os.walk(root):
            for f in files:
                if not f.endswith(".gph"):
                    continue
                rel = os.path.relpath(os.path.join(dirpath, f), root)
                # Base packs are named 'base' or 'base-<region>'; only they may hold L0/L1.
                if not pack.startswith("base") and (rel.startswith("0/") or rel.startswith("1/")):
                    violations.append(f"state pack '{pack}' contains base-level tile {rel}")
                sha = _sha256(os.path.join(dirpath, f))
                if rel in seen and seen[rel][1] != sha:
                    violations.append(f"shared tile {rel} differs: {seen[rel][0]} vs {pack}")
                seen.setdefault(rel, (pack, sha))
    return violations


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Slice one Valhalla build into base + per-state packs.")
    ap.add_argument("--tiles-dir", required=True, help="the single build's tile dir (contains 0/ 1/ 2/)")
    ap.add_argument("--states", required=True, help="states.json (with per-state bbox)")
    ap.add_argument("--out", required=True, help="output dir (out/base, out/<state>)")
    ap.add_argument("--pad-deg", type=float, default=0.0, help="bbox padding in degrees")
    ap.add_argument("--base-id", default="base", help="id for the base pack dir (e.g. base-southcentral)")
    ap.add_argument("--bands", nargs="?", type=int, const=DEFAULT_BAND_MAX_BYTES, default=0,
                    help="after slicing, split the base pack into longitude bands base-0,base-1,… "
                         "each under N bytes (default ~1.9 GB) so every base tar clears GitHub's 2 GB cap. "
                         "Required for a NATIONAL build (the whole-US base is ~2.8 GB).")
    ap.add_argument("--verify", action="store_true", help="after slicing, assert pack consistency")
    args = ap.parse_args(argv)

    states = json.load(open(args.states))
    if isinstance(states, dict):
        states = states.get("states", states.get("regions", []))
    manifest = slice_build(args.tiles_dir, states, args.out, args.pad_deg, args.base_id)
    if args.bands:
        bands = band_split(os.path.join(args.out, args.base_id), args.bands)
        manifest["base"] = {"banded": True, "bands": bands}
        # Persist the band manifest next to the packs (the catalog step reads bboxes here).
        with open(os.path.join(args.out, "base_bands.json"), "w") as fh:
            json.dump(bands, fh, indent=2)
    print(json.dumps(manifest, indent=2))
    if args.verify:
        v = verify_consistency(args.out)
        if v:
            print("CONSISTENCY VIOLATIONS:", file=sys.stderr)
            for x in v:
                print("  " + x, file=sys.stderr)
            return 1
        print("consistency OK: shared tiles byte-identical; no base-level tiles in state packs")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
