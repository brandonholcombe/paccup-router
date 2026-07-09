# PacCup Router — Optimal vs. Actual Route Comparison

A webapp that computes weather-optimal sailing routes for a race and overlays them
against the fleet's **actual** GPS tracks, to quantify how close each boat sailed to
the theoretical best line.

Built initially around the **2026 Pacific Cup** (San Francisco Bay → Kaneohe Bay,
Hawaii, ~2,070 nm) and the boat **Turbo Camper** (Hobie 33, Doublehanded ORR
division), but the race code and boat are parameters — nothing should be hardcoded to
one race.

> Working name `paccup-router` is a placeholder; rename freely.

---

## Goal

For a given race + boat:

1. Pull the actual track (time-series of GPS fixes) from the race tracker.
2. Compute the weather-optimal route using an isochrone router, boat polars, and a
   wind field.
3. Overlay both on a map and report the delta: extra distance sailed, where the two
   lines diverged, and estimated time lost.

---

## Architecture

Python backend (both core libraries are Python), thin JS map frontend.

```
                +------------------+
  YB tracker -->| ingest (decyb)   |--> positions DB (per boat, per timestamp)
                +------------------+
                +------------------+
  GFS / ERA5 -->| weather ingest   |--> GRIB cache
                +------------------+
                          |
                          v
                +------------------+
  ORR polar --> | router           |--> optimal route (isochrone)
                | (libweatherrouting)|
                +------------------+
                          |
                          v
                +------------------+
                | compare + serve  |--> API (FastAPI)
                +------------------+
                          |
                          v
                   Map frontend (MapLibre/Leaflet + time slider)
```

Suggested stack (swappable): **FastAPI** backend, **SQLite/Postgres** for positions,
**MapLibre GL** + **deck.gl** for track rendering. Keep ingest, routing, and serving as
separate modules so each can be run/tested on its own.

---

## Component 1 — Actual tracks (YB Tracking data)

There is **no official public YB API.** The yb.tl race viewer is a client hitting a
small set of endpoints per race code (e.g. `paccup2026`):

- a **RaceSetup** resource (JSON): boat roster, boat IDs, start time, course marks.
- an **AllPositions** resource: full position history for every boat, in a compact
  **custom binary format** (not JSON), with an incremental "latest positions" variant
  for live updates.

**Do not hand-roll the binary parser.** Use the community decoder
[`rahra/decyb`](https://github.com/rahra/decyb) as the reference implementation — a C
CLI decoder (the reliable part) plus a shell script that downloads and decodes a race
into JSON. Point it at `race=paccup2026`. Either shell out to it during ingest or port
its C decode logic to Python.

Confirm the exact live endpoint paths by inspecting the yb.tl viewer's network traffic;
they shift between race cycles, which is why decyb (not a hardcoded URL) is the source
of truth.

**Etiquette / legal:** unofficial feed. Cache aggressively; poll gently (pucks report
every ~15–60 min, so there is no value in frequent polling). Fine for a personal,
single-boat analysis. If this ever goes public or commercial, request a licensed data
feed from YB first.

**Output of this component:** a normalized table of `(boat_id, timestamp, lat, lon)`
plus a boat metadata table, for the whole fleet.

---

## Component 2 — Optimal route (weather routing)

Classic **isochrone weather routing**. Use
[`dakk/libweatherrouting`](https://github.com/dakk/libweatherrouting) — pure Python,
actively maintained, ships a `LinearBestIsoRouter`. Inputs it needs:

- a **wind function** `(lat, lon, time) -> (TWD, TWS)` backed by GRIB data
- a **boat polar** (speed across wind angles/speeds)
- start point + start time + destination (and course marks / exclusion zones)

Optional point/line validity functions to keep the route on water (land-avoidance).

Reference tools to validate output against: **OpenCPN Weather Routing plugin** and
**qtVlm** (both free desktop). Run the same inputs through one of them and confirm the
optimal line matches before trusting the pipeline.

### Polars (critical input) — repeatable process in place

The boat's **ORR certificate** is the polar source: ORR ratings are VPP-derived, so the
certificate *is* a high-quality polar for the exact boat. Adding any boat to the
comparison is a one-command drop-in — see **`data/README.md`** for the full process.

```
python tools/extract_orr_polar.py path/to/TheBoat_ORR_Cert.pdf
```

That parses the cert, writes `polar.pol` / `polar.json` / `polar.csv` into
`data/fleet/<boat-slug>/`, and registers the boat in `data/fleet_index.json`. The
comparison layer enumerates the fleet from that index.

**Turbo Camper is already loaded** (`data/fleet/turbo-camper/`, ORR cert US43280, sail
USA87574). The `.pol` covers TWS 4–24 kt × TWA 52°–180° and reads directly in
qtVlm / OpenCPN / libweatherrouting; the JSON also carries the cert's explicit optimal
upwind/downwind VMG angles per wind speed (worth feeding the router for fidelity at the
beat/run extremes). Its cert also lists a **Pacific Cup–specific TCF (TOT, spinnaker) of
0.8855**, captured in the index and useful for the corrected-time comparison.

For higher-resolution machine polars, ORA sells a Performance Package at
https://offshoreracingrule.org/orr/polar-package. The free path used here — parse the
cert PDF/HTML — scales to the whole fleet at no cost.

### Weather data (the crux of a *fair* comparison)

You must decide **which** wind field you route on — this changes what "optimal" means:

- **ERA5 reanalysis** (Copernicus CDS, free) = what the wind *actually did* →
  theoretical best route in hindsight. Answers "how far from perfect were they?"
- **GFS forecast issued at/just before the start** (NOAA, free) = what a router would
  realistically have advised → answers "did they sail the plan well, given what was
  knowable at the time?"

These produce **different** optimal routes. Do not conflate them — support both modes
explicitly and label which one any given comparison uses. For archived GFS older than
~10 days, use the `noaa-gfs-bdp-pds` bucket on AWS Open Data (free).

---

## Component 3 — Compare + serve

Given the actual track and an optimal route for the same start conditions:

- **Extra distance sailed** — actual great-circle-summed track length vs. optimal.
- **Divergence map** — where (and when) the actual line departed from optimal.
- **Time delta** — estimated time lost, and (for ORR) corrected-time impact.
- **Per-leg breakdown** — which segments of the race cost the most.

Serve these over a small API; render on the frontend as two overlaid tracks with a time
slider so the race can be scrubbed and the lines watched peeling apart.

---

## Build milestones

1. ✅ **Data pipeline first (most unknowns).** `AllPositions3` binary decoder ported to
   Python (`paccup/ybdecode.py`) and verified byte-identical to the `rahra/decyb` C
   reference across 49 boats / 5,804 fixes. Gentle cached fetch (`paccup/ybclient.py`),
   normalized into SQLite (`paccup/db.py`, `paccup/ingest.py`). Turbo Camper's track
   verified sane and rendered on a globe.
2. ✅ **Router.** `weatherrouting` (PyPI `weatherrouting==0.2.3`, not `libweatherrouting`)
   driven from `paccup/router.py` with Turbo Camper's ORR `.pol`; produces a full
   isochrone-optimal SF→Hawaii route (~2,083 nm, matches the classic
   dive-south-for-the-trades shape).
3. ✅ **Real weather.** `paccup/weather.py` defines a `WeatherField` (gridded u/v/temp/
   pressure) behind a pluggable `WeatherSource`. Backend 1 = **Open-Meteo** (no key,
   serves both **GFS forecast** and **ERA5 reanalysis** — the two required modes). A
   direct-GRIB backend (Copernicus CDS / NOAA) can implement the same interface later
   for higher fidelity. The field feeds both the router (`RouterGrib` adapter) and the
   globe's wind overlay.

   **ERA5 latency, handled honestly.** ERA5 reanalysis lags real time by ~5 days, and
   the Open-Meteo archive's default `best_match` *silently substitutes forecast data*
   for that trailing window — which would quietly contaminate the "hindsight" line the
   whole comparison rests on. Instead we request `models=era5,ecmwf_ifs025` on one grid
   and **blend with provenance**: genuine ERA5 where it exists, IFS forecast to backfill
   the unsettled tail, tagged per-hour in `WeatherField.src_time`. A `hindsight_horizon`
   (last genuine-reanalysis epoch) and `forecast_frac` (share of the optimal line still
   forecast-backed) flow through the router → compare → API, and the frontend shows
   "ERA5 lags ~5 days: hindsight beyond <date> uses forecast". For a live race whose
   whole elapsed window is <5 days old, `forecast_frac` is 1.0 — the comparison is honest
   about being forecast-based until reanalysis settles, rather than pretending otherwise.
4. ✅ **Comparison + metrics.** `paccup/compare.py` holds start/endpoint/weather equal
   and reports extra distance, time lost, corrected-time impact (PacCup TCF from the ORR
   cert, not YB's generic factor), time-aligned divergence, and a per-day breakdown.
   First result: Turbo Camper ~2.0 h off optimal over day one (17.5 nm max divergence).
5. ✅ **Frontend.** deck.gl `GlobeView` SPA (`frontend/`) served by the API: fleet +
   selected actual (amber) + optimal (green) + overlays (**wind · current · SST · waves ·
   sea-level pressure/the High**), all live from the API. A **TripsLayer timeline** scrubs/
   replays actual vs. hindsight-optimal through time. Later-starting divisions (Pac Cup
   starts are staggered) are detected and labelled **not-started** rather than mis-ranked.
   **Standings** are sortable (corrected time / optimal ETA / distance to finish / sailed)
   and **filterable by division** (`/divisions`, `/standings?division=`). A **nav HUD**
   shows the selected boat's heading, speed, distance-to-finish, % complete and estimated
   finish, scrub-aware. **Critical points** (`paccup/critical.py`) mark high-leverage
   spots on each optimal route — gybe decisions, ridge/wind transitions, sharp angles —
   and every route step reports COG/SOG/TWA/TWS/VMG/polar-% on hover. Backend is FastAPI
   (`paccup/api.py`); run `uvicorn paccup.api:app`.

   **Rolling optimal (scrub-aware "optimal from here").** `paccup/rolling.py` back-computes,
   at each ~6h anchor along a boat's actual track, the weather-optimal *remaining* route from
   that real position to the finish. Scrubbing the timeline swaps to the anchor nearest-below
   the cursor, so the dashed optimal line recedes and reshapes as the boat progresses —
   answering "from where they actually were at time T, what was the fastest way home?" Because
   it looks forward past "now", it routes on a **seamless GFS field** (Open-Meteo `past_days`
   history blended into the 16-day forecast — ERA5 can't, it doesn't exist for the future).
   All anchors share **one** weather fetch, and the whole family is computed **server-side and
   cached** (`/boats/{id}/rolling`, ~14 KB/boat), so the client only does a lookup per frame —
   cheap enough to scrub on a phone. Cadence is a tunable query param.

   **Multi-boat compare (up to 5).** Selection is a set, not a single boat: click standings
   rows (or the add-boat dropdown) to compare up to five at once, each with its own hue for
   actual (solid) + rolling optimal (dashed). The metrics panel shows a compact per-boat row
   (time lost / corrected / max divergence / optimal ETA-from-cursor); the primary (first)
   boat keeps the ERA5 hindsight line and the critical-point hover.
6. ✅ **Live mode.** `paccup/refresh.py` pulls new positions and re-routes **only the boats
   whose latest fix advanced** (per-boat `boat_at` state) — if nothing moved it makes zero
   Open-Meteo calls. When boats did move it shares **one GFS + one ERA5 corridor field**
   across them (two fetches per pass, not one per boat), and a weather failure (e.g. a 429)
   skips that pass gracefully and retries next cycle. Run via `scripts/poll.py` (interval)
   or the in-app poller (`PACCUP_POLL=1`); a k8s CronJob later. `/api/status` reports
   freshness (last pull, latest fix, boats moved/recomputed).

### Running it locally
```
uvicorn paccup.api:app --port 8000       # serves API + built frontend at http://127.0.0.1:8000
python scripts/poll.py --interval 900     # keep data + routes fresh (separate process)
# or: PACCUP_POLL=1 uvicorn paccup.api:app   # API self-refreshes in the background
```
Frontend dev with hot reload: `cd frontend && npm run dev` (proxies /api to :8000).

### Weather API key (Open-Meteo Professional)
The free Open-Meteo tier rate-limits (HTTP 429) under load and is non-commercial only.
Set a paid key and every source (GFS forecast, ERA5 archive, Marine) switches to the
`customer-*.open-meteo.com` host automatically — no code change:
```
export OPENMETEO_API_KEY=...    # before uvicorn / poll.py
```
**Professional ($99/mo)** is required because the ERA5 hindsight comparison uses the
Historical API (Professional-only); Standard covers GFS + Marine but not ERA5. In
Kubernetes this is a Secret env var on the API + poller pods.

### Units gotcha (worth remembering)
`weatherrouting`'s `Grib.get_wind_at` must return **(TWD°, TWS in m/s)** — the router
converts to knots internally before hitting the polar. And `Routing(track=[start,
finish])` must be called **without** `start_position` (that flag makes it route toward
`track[0]`, i.e. back to the start).

---

## Open questions / decisions to make

- Confirm exact YB endpoint paths for `paccup2026` (inspect viewer traffic).
- ~~Obtain Turbo Camper's ORR certificate for the polar.~~ Done — see `data/`.
- Frontend framework (MapLibre vs. Leaflet) and whether deck.gl is warranted.
- DB choice (SQLite is enough to start).
- How to model current (RTOFS) and waves — v1 can be wind-only; note the simplification.

---

## Key references

- YB decoder: https://github.com/rahra/decyb
- Weather routing library: https://github.com/dakk/libweatherrouting
- OpenCPN Weather Routing plugin: https://opencpn.org/OpenCPN/plugins/weatherroute.html
- Race tracker (2026): https://yb.tl/paccup2026
- Pacific Cup tracking/report links: https://admin.pacificcup.org/trackinglinks
- Standings (corrected-time scoring): https://admin.pacificcup.org/standings
