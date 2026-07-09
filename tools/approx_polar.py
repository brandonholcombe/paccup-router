#!/usr/bin/env python3
"""Give a boat an *approximate* polar borrowed from a same-class boat.

PHRF boats have no ORR certificate, so no VPP polar exists to download. When a
PHRF boat shares an exact class with an ORR boat we already have (e.g. a Hobie
33 in the PHRF fleet vs. Turbo Camper), its polar is a reasonable proxy. This
tool copies that polar and registers the boat in the fleet index flagged
``approx: true`` so the app can label it and callers can treat it accordingly.

    # auto-match every track-only boat by class against the real-polar fleet
    python tools/approx_polar.py --auto

    # or one boat explicitly
    python tools/approx_polar.py --slug bazinga --name Bazinga --from turbo-camper

Corrected-time for an approximated boat falls back to its YB handicap (no PacCup
ORR TCF exists), so `pacific_cup_tcf_tot_spin` is left null in the index.
"""
import argparse, json, os, re, shutil, sqlite3

HERE = os.path.dirname(__file__)
DATA = os.path.join(HERE, "..", "data")
FLEET = os.path.join(DATA, "fleet")
INDEX = os.path.join(DATA, "fleet_index.json")
DB = os.path.join(DATA, "positions.db")


def norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def load_index():
    return json.load(open(INDEX)) if os.path.exists(INDEX) else {}


def db_boats(race):
    conn = sqlite3.connect(DB); conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT boat_id, name, model, sail FROM boats WHERE race_code=?", (race,)).fetchall()
    conn.close()
    return rows


def copy_from(slug, name, sail, klass, src_slug, idx):
    src = idx[src_slug]
    src_dir = os.path.join(FLEET, src_slug)
    dst_dir = os.path.join(FLEET, slug)
    os.makedirs(dst_dir, exist_ok=True)
    for fn in ("polar.pol", "polar.json", "polar.csv"):
        s = os.path.join(src_dir, fn)
        if os.path.exists(s):
            shutil.copyfile(s, os.path.join(dst_dir, fn))
    idx[slug] = {
        "boat": name, "sail": sail, "class": klass,
        "dir": f"data/fleet/{slug}", "polar": f"data/fleet/{slug}/polar.pol",
        "pacific_cup_tcf_tot_spin": None,        # PHRF: no ORR TCF; use YB handicap
        "approx": True, "approx_from": src_slug, "approx_class": src.get("class"),
    }


def auto(race):
    idx = load_index()
    boats = db_boats(race)
    # sources = real (non-approx) polars, keyed by normalized DB model
    have_names = {v["boat"] for v in idx.values()}
    model_to_slug = {}
    for slug, info in idx.items():
        if info.get("approx"):
            continue
        row = next((b for b in boats if b["name"] == info["boat"]), None)
        if row and row["model"]:
            model_to_slug.setdefault(norm(row["model"]), slug)

    added, skipped = [], []
    for b in boats:
        if b["name"] in have_names:
            continue  # already has a (real) polar
        src = model_to_slug.get(norm(b["model"]))
        slug = re.sub(r"[^a-z0-9]+", "-", b["name"].lower()).strip("-")
        if src:
            copy_from(slug, b["name"], b["sail"], b["model"], src, idx)
            added.append((b["name"], b["model"], src))
        else:
            skipped.append((b["name"], b["model"]))

    with open(INDEX, "w") as f:
        json.dump(idx, f, indent=2, sort_keys=True)
    print(f"approximated {len(added)} boats:")
    for n, m, s in added:
        print(f"  {n:<20} {m:<18} <- {s}")
    print(f"no same-class source for {len(skipped)} (stay track-only):")
    for n, m in skipped:
        print(f"  {n:<20} {m}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--auto", action="store_true", help="Match every track-only boat by class")
    ap.add_argument("--race", default="paccup2026")
    ap.add_argument("--slug"); ap.add_argument("--name"); ap.add_argument("--sail", default="")
    ap.add_argument("--klass", default=""); ap.add_argument("--from", dest="src")
    args = ap.parse_args()
    if args.auto:
        auto(args.race)
    else:
        idx = load_index()
        copy_from(args.slug, args.name, args.sail, args.klass, args.src, idx)
        with open(INDEX, "w") as f:
            json.dump(idx, f, indent=2, sort_keys=True)
        print(f"approximated {args.name} <- {args.src}")


if __name__ == "__main__":
    main()
