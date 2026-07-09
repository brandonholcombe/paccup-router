# Fleet data & how to add a boat

Each boat the comparison covers gets one folder here, derived from its 2026 ORR
certificate. Adding a boat is a single command — no manual transcription.

## Layout

```
data/
  fleet_index.json              # manifest: one entry per boat (name, sail, class, cert#, PacCup TCF, paths)
  fleet/
    <boat-slug>/
      cert.pdf                  # the source ORR certificate — source of truth, keep it
      cert.txt                  # text extracted from the cert (for debugging / re-parsing)
      polar.pol                 # TWA x TWS boat-speed grid — feeds qtVlm / OpenCPN / libweatherrouting
      polar.json                # grid + explicit optimal upwind/downwind VMG angles + metadata
      polar.csv                 # human-readable
```

`<boat-slug>` is the boat name lowercased with non-alphanumerics turned to hyphens
(e.g. `Turbo Camper` -> `turbo-camper`).

## Add a boat

1. Get the boat's **2026 ORR certificate PDF**. Sources:
   - The 2026 ORR valid-certificate list (regattaman.com) — each boat links to its
     certificate (served as an HTML page; print/save to PDF).
   - ORA Performance Package (paid) for higher-resolution machine polars:
     https://offshoreracingrule.org/orr/polar-package
2. Run:
   ```
   python tools/extract_orr_polar.py path/to/TheBoat_ORR_Cert.pdf
   ```
   Optional `--slug my-name` to override the folder name.

   **HTML certs (no PDF needed).** regattaman serves each boat's cert as an HTML
   page; the tool reads those directly and even fetches them:
   ```
   python tools/extract_orr_polar.py --url "https://www.regattaman.com/cert_form.php?sku=..." \
       --slug shaman --name "Shaman" --sail 5166 --klass "Cal 40" --cert US41391
   ```
   Find the `sku` on the ORR valid list (`regattaman.com/valid_list_ora.php?crule=ORR`).
   The HTML path also mines the PacCup TOT (spin) TCF from the cert's embedded JSON.
   Metadata overrides (`--name/--sail/--klass/--cert`) exist because the HTML text is
   single-spaced and the PDF-tuned field regexes can't always split label from value.
3. Done — the tool creates `data/fleet/<slug>/` with all polar files and updates
   `data/fleet_index.json`.

## PHRF boats — approximate polars

PHRF-rated boats have **no ORR certificate**, so no VPP polar exists to download.
When a PHRF boat shares an exact class with an ORR boat already loaded, its polar is
a reasonable proxy:

```
python tools/approx_polar.py --auto        # match every track-only boat by class
```

This copies the same-class ORR boat's polar and registers the boat flagged
`"approx": true` (with `approx_from` / `approx_class`) in `fleet_index.json`. The app
labels these boats "~approx (Class)" and their corrected time falls back to the YB
handicap (no ORR TCF). Boats with no same-class source stay track-only.

The 2026 PacCup fleet: 34 ORR-rated (32 with certs pulled; Halawa + Maritimo 160 need a
manual SKU — their certs aren't on the ORA valid-list page), 15 PHRF (5 class-approximated,
10 track-only).

## Notes

- The parser uses the **first** "Boat Speed Polars" table (base VPP, no boat-boat
  interaction). ORR certs also include an interaction-adjusted table; if you ever want
  that variant, extend the parser to read the second occurrence.
- Certs where text extraction fails (scanned/odd fonts) will raise a clear error; inspect
  the boat's `cert.txt` to see what the parser saw.
- Only the base grid (TWA 52°-180°) goes into `.pol`. The cert's explicit best-VMG beat
  and run angles per wind speed are preserved in `polar.json` under `optimal_upwind` /
  `optimal_downwind` for higher-fidelity routing at the extremes.
- All boats use the same TWS columns (4-24 kt) and TWA rows on the ORR form, so polars
  are directly comparable across the fleet.
