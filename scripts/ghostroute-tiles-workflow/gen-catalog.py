#!/usr/bin/env python3
"""gen-catalog.py — emit the tileSchema:2 catalog.json for the national build.

For every ghostroute_<id>_tiles.tar in --assets-dir, emit a catalog pack with:
  - kind:  'base'      for base-*  (the shared L0/L1 longitude bands + PR base)
           'state-l2'  otherwise   (per-state local tiles + camera/POI)
  - bbox:  computed from the pack's ACTUAL tile files (slice_tiles.bbox_for_paths),
           never guessed — accurate for bands, PR base, and state packs alike.
  - sizeBytes + sha256: from the tar. (sha256 also fixes the long-standing empty-
    integrity-hash gap; it doubles as the content-addressed `version` so the app
    only re-downloads a pack whose bytes actually changed.)
  - name:  state name from states.json; "US Base <id>" for base packs.

The app (routingTilePackService) reads tileSchema:2 → installs base band(s) covering
the route + per-state L2, and shouldWipeForSchema replaces any legacy per-state packs.
"""
import argparse
import datetime
import hashlib
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import slice_tiles as st  # noqa: E402  (bbox_for_paths / parse_tile_path)


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def pack_bbox(pack_dir: str) -> dict | None:
    """Union bbox over the pack's .gph tiles (non-tiles like sidecars are ignored)."""
    rels = []
    for dirpath, _dirs, files in os.walk(pack_dir):
        for f in files:
            if f.endswith(".gph"):
                rels.append(os.path.relpath(os.path.join(dirpath, f), pack_dir))
    return st.bbox_for_paths(rels)


def _addr_asset_entry(pid: str, tar_name: str, sqlite_name: str, assets_dir: str,
                      packs_dir: str, repo: str, tag: str) -> dict:
    """One catalog asset descriptor for a single addr tar. `uncompressedBytes` = the
    matching addr-*.sqlite size on disk (the on-device storage cost the Offline UI shows);
    `version` is content-addressed (sha256) so the app re-fetches a part ONLY when its
    bytes change."""
    addr_tar = os.path.join(assets_dir, tar_name)
    raw = os.path.join(packs_dir, pid, sqlite_name)
    uncompressed = os.path.getsize(raw) if os.path.isfile(raw) else 0
    sh = sha256(addr_tar)
    return {
        "asset": tar_name,
        "url": f"https://github.com/{repo}/releases/download/{tag}/{tar_name}",
        "sizeBytes": os.path.getsize(addr_tar),  # download size (uncompressed tar)
        "uncompressedBytes": uncompressed,        # addr db size on disk after extract
        "sha256": sh,
        "version": sh,                            # content-addressed: re-fetch only on change
    }


def _discover_addr_tars(pid: str, assets_dir: str) -> list[tuple[str, str]]:
    """Find this state's separate addr tar(s), returning [(tar_name, sqlite_name)] in
    part order. Two shapes, mutually exclusive:
      * SINGLE   ghostroute_<id>_addr.tar        -> addr-<id>.sqlite   (medium-large state
                                                    whose db was >tile-tar-budget but fit
                                                    one <2 GB addr tar)
      * N-WAY    ghostroute_<id>_addr_p<n>.tar   -> addr-<id>-p<n>.sqlite  (giant state
                                                    whose db was split into lat bands)
    Small/medium states ship the addr db IN the tile tar and have neither -> []."""
    parts: list[tuple[int, str, str]] = []
    prefix = f"ghostroute_{pid}_addr_p"
    for fn in os.listdir(assets_dir):
        if fn.startswith(prefix) and fn.endswith(".tar"):
            try:
                n = int(fn[len(prefix):-len(".tar")])
            except ValueError:
                continue
            parts.append((n, fn, f"addr-{pid}-p{n}.sqlite"))
    if parts:
        parts.sort(key=lambda t: t[0])
        return [(fn, sq) for _n, fn, sq in parts]
    single = f"ghostroute_{pid}_addr.tar"
    if os.path.isfile(os.path.join(assets_dir, single)):
        return [(single, f"addr-{pid}.sqlite")]
    return []


def addresses_block(pid: str, assets_dir: str, packs_dir: str, repo: str, tag: str):
    """If a giant state's addr db was too big for the tile tar, build-national.sh ships it
    as its OWN tar(s) (the AUTO-FALLBACK — see §7 there): ONE ghostroute_<id>_addr.tar when
    it fit a single <2 GB asset, or N ghostroute_<id>_addr_p<n>.tar latitude-banded parts
    when even one file overflowed (FL/CA/TX, 2026-07-03). Emit an `addresses` block so
    routingTilePackService installs each via the SAME native installTilePack path (extracts
    addr-<id>[-p<n>].sqlite into tilesDir, where addressSearchService.discover() finds and
    UNIONS every addr-*.sqlite — identical to an in-tar addr db). Uncompressed tars on
    purpose: the device untars with the existing TileTarExtractor, no on-device gunzip / new
    dependency.

    SHAPE (backward-readable): the block ALWAYS carries an `assets` LIST — one entry per
    part — which new clients iterate. For the common single-part case it ALSO emits the
    legacy top-level single-asset fields (asset/url/sizeBytes/uncompressedBytes/sha256/
    version) so a pre-N-way client (which only reads those) still installs the one part.
    A multi-part block omits the legacy top-level fields (there is no single asset to name),
    so such a client sees no legacy fields and simply skips that state's separate addresses
    (routing unaffected; it falls back to the online leg) rather than installing only part 1.

    Small/medium states ship the addr db INSIDE the tile tar and have NO addr tar — this
    returns None for them (no block; the app just extracts the addr db from the tile pack).
    """
    tars = _discover_addr_tars(pid, assets_dir)
    if not tars:
        return None
    assets = [
        _addr_asset_entry(pid, tar_name, sqlite_name, assets_dir, packs_dir, repo, tag)
        for tar_name, sqlite_name in tars
    ]
    block: dict = {"assets": assets}
    if len(assets) == 1:
        # Backward-compat: mirror the single asset's fields at the top level for old clients.
        block.update(assets[0])
    return block


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--packs-dir", required=True, help="sliced pack dirs (for bbox from tiles)")
    ap.add_argument("--assets-dir", required=True, help="the tars (for size + sha256)")
    ap.add_argument("--states", required=True, help="states.json (state names + fallback bbox)")
    ap.add_argument("--repo", required=True, help="owner/repo of the tiles release")
    ap.add_argument("--tag", required=True, help="catalog release tag (e.g. tiles-latest)")
    ap.add_argument(
        "--asset-tag",
        default=None,
        help="immutable release tag hosting .tar assets (defaults to --tag; e.g. tiles-2026-11-30)",
    )
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    asset_tag = args.asset_tag or args.tag

    states = json.load(open(args.states))
    states = states.get("regions", states) if isinstance(states, dict) else states
    state_by_id = {s["id"]: s for s in states}

    packs = []
    for fn in sorted(os.listdir(args.assets_dir)):
        if not (fn.startswith("ghostroute_") and fn.endswith("_tiles.tar")):
            continue
        pid = fn[len("ghostroute_"):-len("_tiles.tar")]
        tar = os.path.join(args.assets_dir, fn)
        pack_dir = os.path.join(args.packs_dir, pid)
        bbox = pack_bbox(pack_dir) if os.path.isdir(pack_dir) else None
        if bbox is None:  # fallback to the declared state bbox (e.g. tar present, dir pruned)
            bbox = state_by_id.get(pid, {}).get("bbox")
        if bbox is None:
            raise SystemExit(f"gen-catalog: no bbox for pack {pid} (no tiles, no states.json entry)")
        is_base = pid.startswith("base")
        sh = sha256(tar)
        entry = {
            "id": pid,
            "name": f"US Base {pid}" if is_base else state_by_id.get(pid, {}).get("name", pid),
            "asset": fn,
            "url": f"https://github.com/{args.repo}/releases/download/{asset_tag}/{fn}",
            "sizeBytes": os.path.getsize(tar),
            "sha256": sh,
            "bbox": bbox,
            "version": sh,  # content-addressed: re-download only when bytes change
            "kind": "base" if is_base else "state-l2",
        }
        # Optional separate address asset (only giant states whose addr db didn't fit
        # in-tar). Absent block = addr db shipped inside this pack's tile tar.
        addrs = addresses_block(pid, args.assets_dir, args.packs_dir, args.repo, asset_tag)
        if addrs is not None:
            entry["addresses"] = addrs
        packs.append(entry)

    now = datetime.datetime.now(datetime.timezone.utc)
    catalog = {
        "version": f"national-{now.strftime('%Y-%m-%dT%H%MZ')}",
        "generatedAt": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "assetTag": asset_tag,
        "tileSchema": 2,
        "packs": packs,
    }
    n_base = sum(1 for p in packs if p["kind"] == "base")
    if n_base == 0:
        raise SystemExit("gen-catalog: no base packs — the app cannot route without a base. Aborting.")
    json.dump(catalog, open(args.out, "w"), indent=1)
    print(f"catalog: {len(packs)} packs ({n_base} base + {len(packs) - n_base} state-l2) → {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
