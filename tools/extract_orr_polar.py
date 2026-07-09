#!/usr/bin/env python3
"""
Extract a boat's VPP polar + key metadata from a 2026 ORR certificate and store it in
the fleet directory under a standard layout. Adding a boat to the comparison is then:

    python tools/extract_orr_polar.py path/to/SomeBoat_ORR_Cert.pdf

Which produces:
    data/fleet/<boat-slug>/cert.pdf        (copy of the source cert = source of truth)
    data/fleet/<boat-slug>/cert.txt        (extracted text, for debugging/re-parsing)
    data/fleet/<boat-slug>/polar.pol        (TWA x TWS grid; qtVlm/OpenCPN/libweatherrouting)
    data/fleet/<boat-slug>/polar.json       (grid + optimal VMG angles + metadata)
    data/fleet/<boat-slug>/polar.csv        (human-readable)
and updates:
    data/fleet_index.json                   (manifest of every boat added)

Text extraction uses pdfplumber (pure pip, cross-platform). If a boat's cert is only
available as the ORR HTML page, save it and pass --text after a manual html->text, or
extend `read_pdf_text` to parse HTML.
"""
import sys, os, re, json, csv, shutil, argparse

DATA = os.path.join(os.path.dirname(__file__), "..", "data")
FLEET = os.path.join(DATA, "fleet")
INDEX = os.path.join(DATA, "fleet_index.json")


def read_pdf_text(path):
    import pdfplumber
    out = []
    with pdfplumber.open(path) as pdf:
        for pg in pdf.pages:
            # layout=True keeps columns roughly aligned, like `pdftotext -layout`
            out.append(pg.extract_text(layout=True) or "")
    return "\n".join(out)


def read_html_text(raw_html):
    """Flatten a regattaman `cert_form.php` HTML cert into layout text.

    One line per table row, cells space-separated — which lands the polar rows
    ("52° 3.40 ...", "Up Angle ...", "Dn Angle ...") in the same shape the PDF
    parser already expects. Returns (layout_text, raw_html) so the caller can
    still mine the raw markup (the TCF table is an HTML-encoded JSON blob that
    tag-stripping would discard)."""
    import html as _html
    t = raw_html
    t = re.sub(r"(?i)</tr>", "\n", t)
    t = re.sub(r"(?i)</t[dh]>", " ", t)
    t = re.sub(r"(?i)<br[^>]*>", "\n", t)
    t = re.sub(r"<[^>]+>", " ", t)
    t = _html.unescape(t)
    t = "\n".join(re.sub(r"[ \t]+", " ", ln).strip() for ln in t.splitlines())
    return t


def fetch_url(url):
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 paccup-router"})
    with urllib.request.urlopen(req, timeout=45) as r:
        return r.read().decode("utf-8", "replace")


def paccup_tcf_from_html(raw_html):
    """Pull the Pacific Cup TOT (spin) factor from the cert's embedded JSON."""
    import html as _html
    u = _html.unescape(raw_html)
    m = re.search(r'\{[^{}]*"course"\s*:\s*"Pacific Cup"[^{}]*\}', u)
    if not m:
        return None
    ms = re.search(r'"spin"\s*:\s*"?([\d.]+)"?', m.group(0))
    return float(ms.group(1)) if ms and ms.group(1) not in ("", "null") else None


def slugify(name):
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return s or "boat"


def _floats(line):
    # pull numeric tokens (strip commas, degree signs, 'kts')
    toks = re.findall(r"-?\d[\d,]*\.?\d*", line.replace(",", ""))
    return [float(t) for t in toks]


def parse_cert(text, raw_html=None):
    """Parse the fields and the FIRST 'Boat Speed Polars' table (no boat-boat interaction).

    ``raw_html`` (the un-stripped cert markup, when the source was HTML) lets us
    read the PacCup TCF from the embedded JSON, which tag-stripping removes.
    """
    meta = {}

    # Boat name + sail: header line "<Name> USA#####" (appears under 'Certificate Data')
    m = re.search(r"\n\s*([A-Za-z0-9'&/.\- ]+?)\s+([A-Z]{2,3}\d{2,6})\s*\n", text)
    if m:
        meta["boat"] = m.group(1).strip()
        meta["sail"] = m.group(2).strip()

    # Cert data is two columns of "Label: value". pdfplumber may collapse the inter-column
    # gap to single spaces, which makes "value vs. next label" ambiguous when the value is
    # itself multi-word (e.g. an owner name). So anchor each value to the label that follows
    # it in the ORR layout when known; otherwise stop at 2+ spaces or end of line.
    def field(label, stop=None, pat=r"(.+?)"):
        term = r"(?=\s+" + re.escape(stop) + r")" if stop else r"(?=\s{2,}|$)"
        mm = re.search(re.escape(label) + r"\s*" + pat + term, text)
        return mm.group(1).strip() if mm else None

    meta["orr_type"] = field("ORR Type:")
    meta["class"] = field("Class:", stop="Build Date:")
    meta["owner"] = field("Owner(s):", stop="Issue Date:")
    meta["orr_cert"] = field("Certification #:", pat=r"([A-Za-z0-9]+)")
    vy = field("Valid Year:", r"(\d{4})")
    meta["valid_year"] = int(vy) if vy else None
    gph = re.search(r"General Purpose Handicap\(GPH\):\s*([\d.]+)", text)
    meta["gph_spm"] = float(gph.group(1)) if gph else None
    if raw_html:
        meta["pacific_cup_tcf_tot_spin"] = paccup_tcf_from_html(raw_html)
    else:
        pc = re.search(r"Pacific Cup\s+([\d.]+)", text)
        meta["pacific_cup_tcf_tot_spin"] = float(pc.group(1)) if pc else None
    meta["source"] = "2026 ORR Certificate (VPP predicted speeds, no boat-boat interaction table)"

    # --- polar table (first occurrence) ---
    start = text.find("Table of Boat Speed Polars")
    if start == -1:
        raise ValueError("Could not find 'Table of Boat Speed Polars' in cert text.")
    block = text[start:start + 3000]
    lines = [ln for ln in block.splitlines() if ln.strip()]

    # TWS header: in the PDF it's its own line; in the flattened HTML it's merged
    # into the title line. Search for it and stop before "Up Angle" either way.
    mt = re.search(r"True Wind Speed(.*?)(?:Up Angle)", block, re.S)
    tws = None
    if mt:
        tws = [int(round(x)) for x in _floats(mt.group(1)) if 0 < x <= 40][:9]

    up_angle = up_speed = dn_angle = dn_speed = None
    grid = {}
    for ln in lines:
        s = ln.strip()
        if s.startswith("True Wind Speed") and not tws:
            tws = [int(round(x)) for x in _floats(s)]
        elif s.startswith("Up Angle"):
            up_angle = _floats(s)
        elif s.startswith("Speed Upkts"):
            up_speed = _floats(s)
        elif s.startswith("Speed Dnkts"):
            dn_speed = _floats(s)
        elif s.startswith("Dn Angle"):
            dn_angle = _floats(s)
            break  # Dn Angle is the last row of the table
        else:
            m2 = re.match(r"^(\d{2,3})°?\s+(.*)", s)
            if m2 and tws:
                vals = _floats(m2.group(2))
                if len(vals) >= len(tws):
                    grid[int(m2.group(1))] = vals[:len(tws)]

    if not (tws and grid):
        raise ValueError("Failed to parse polar grid.")

    return meta, {
        "tws_kts": tws,
        "optimal_upwind": {"twa_deg": up_angle, "bsp_kts": up_speed},
        "grid_twa_deg": {str(k): grid[k] for k in sorted(grid)},
        "optimal_downwind": {"twa_deg": dn_angle, "bsp_kts": dn_speed},
    }


def write_outputs(slug, meta, polar, src_pdf, text):
    d = os.path.join(FLEET, slug)
    os.makedirs(d, exist_ok=True)
    if src_pdf and os.path.abspath(src_pdf) != os.path.abspath(os.path.join(d, "cert.pdf")):
        shutil.copyfile(src_pdf, os.path.join(d, "cert.pdf"))
    with open(os.path.join(d, "cert.txt"), "w") as f:
        f.write(text)

    with open(os.path.join(d, "polar.json"), "w") as f:
        json.dump({"meta": meta, **polar}, f, indent=2)

    tws = polar["tws_kts"]
    grid = polar["grid_twa_deg"]
    with open(os.path.join(d, "polar.pol"), "w") as f:
        f.write("twa/tws\t" + "\t".join(map(str, tws)) + "\n")
        for twa in sorted(grid, key=lambda x: int(x)):
            f.write(twa + "\t" + "\t".join(f"{v:.2f}" for v in grid[twa]) + "\n")

    with open(os.path.join(d, "polar.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["TWA_deg"] + [f"{t}kt" for t in tws])
        for twa in sorted(grid, key=lambda x: int(x)):
            w.writerow([twa] + grid[twa])
    return d


def update_index(slug, meta):
    idx = {}
    if os.path.exists(INDEX):
        idx = json.load(open(INDEX))
    idx[slug] = {
        "boat": meta.get("boat"),
        "sail": meta.get("sail"),
        "class": meta.get("class"),
        "orr_cert": meta.get("orr_cert"),
        "pacific_cup_tcf_tot_spin": meta.get("pacific_cup_tcf_tot_spin"),
        "dir": f"data/fleet/{slug}",
        "polar": f"data/fleet/{slug}/polar.pol",
    }
    os.makedirs(DATA, exist_ok=True)
    with open(INDEX, "w") as f:
        json.dump(idx, f, indent=2, sort_keys=True)
    return idx


def main():
    ap = argparse.ArgumentParser(description="Extract ORR cert polar into the fleet store.")
    ap.add_argument("cert", nargs="?", help="Path to the ORR certificate PDF or HTML file")
    ap.add_argument("--url", help="Fetch the cert from a regattaman cert_form.php URL instead")
    ap.add_argument("--slug", help="Override the boat slug (default: derived from boat name)")
    ap.add_argument("--name", help="Override boat name (useful for HTML certs)")
    ap.add_argument("--sail", help="Override sail number")
    ap.add_argument("--klass", help="Override class")
    ap.add_argument("--cert", dest="cert_no", help="Override certificate number")
    args = ap.parse_args()

    raw_html = None
    if args.url:
        raw_html = fetch_url(args.url)
        text = read_html_text(raw_html)
        src = None  # nothing local to copy
    elif args.cert and args.cert.lower().endswith((".html", ".htm")):
        raw_html = open(args.cert, encoding="utf-8", errors="replace").read()
        text = read_html_text(raw_html)
        src = None
    elif args.cert:
        text = read_pdf_text(args.cert)
        src = args.cert
    else:
        ap.error("provide a cert file or --url")

    meta, polar = parse_cert(text, raw_html=raw_html)
    if args.name:
        meta["boat"] = args.name
    if args.sail:
        meta["sail"] = args.sail
    if args.klass:
        meta["class"] = args.klass
    if args.cert_no:
        meta["orr_cert"] = args.cert_no
    slug = args.slug or slugify(meta.get("boat") or (os.path.splitext(os.path.basename(args.cert))[0] if args.cert else "boat"))
    d = write_outputs(slug, meta, polar, src, text)
    update_index(slug, meta)
    print(f"Added '{meta.get('boat')}' ({meta.get('sail')}) -> {d}")
    print(f"  class={meta.get('class')}  cert={meta.get('orr_cert')}  "
          f"PacCupTCF={meta.get('pacific_cup_tcf_tot_spin')}  TWS={polar['tws_kts']}")


if __name__ == "__main__":
    main()
