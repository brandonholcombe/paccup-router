import { Deck, _GlobeView as GlobeView } from '@deck.gl/core';
import { GeoJsonLayer, PathLayer, ScatterplotLayer, SolidPolygonLayer, LineLayer, BitmapLayer, IconLayer } from '@deck.gl/layers';
import { TripsLayer } from '@deck.gl/geo-layers';
import { PathStyleExtension } from '@deck.gl/extensions';

const RACE = 'paccup2026';
const API = (p) => fetch(`/api/races/${RACE}${p}`).then((r) => r.json());
const MAX_SEL = 5;   // compare up to this many boats at once
const DEFAULT_BOAT = 'Turbo Camper';   // auto-selected on first load

const C = {
  ocean: [11, 40, 54], land: [32, 49, 58], landEdge: [150, 190, 200, 70],
  fleet: [127, 176, 190], actual: [246, 162, 74], optimal: [56, 225, 176],
  routeHome: [120, 200, 245], start: [143, 208, 230], finish: [240, 208, 96],
};
// One distinct hue per selected boat; actual track is solid, its rolling
// optimal is the same hue but dashed. Index = position in state.selectedIds.
const BOAT_COLORS = [
  [246, 162, 74],   // amber
  [90, 198, 255],   // blue
  [120, 235, 150],  // green
  [236, 120, 190],  // pink
  [246, 224, 94],   // yellow
];
const dashExt = new PathStyleExtension({ dash: true });

// Boat marker = a small arrowhead/hull triangle pointing along the boat's
// heading, drawn as a SolidPolygon (texture/icon layers don't render in this
// GLES setup; SolidPolygon does). Size is in degrees so it scales with zoom.
const D2R_ = Math.PI / 180;
function boatTriangle(lat, lon, cog, sizeDeg) {
  const o = (d, brg) => {
    const r = brg * D2R_;
    return [lon + (d * Math.sin(r)) / Math.max(0.2, Math.cos(lat * D2R_)), lat + d * Math.cos(r)];
  };
  return [o(sizeDeg, cog), o(sizeDeg * 0.6, cog + 145), o(sizeDeg * 0.6, cog - 145)];
}
const ramp = (t, stops) => {
  t = Math.max(0, Math.min(1, t));
  const x = t * (stops.length - 1), i = Math.min(Math.floor(x), stops.length - 2), f = x - i;
  return stops[i].map((v, k) => Math.round(v + (stops[i + 1][k] - v) * f));
};
const windColor = (sp) => ramp(sp / 13, [[75, 123, 236], [56, 225, 176], [246, 224, 94], [246, 162, 74], [232, 80, 58]]);
const currentColor = (sp) => ramp(sp / 1.2, [[40, 60, 120], [90, 140, 220], [120, 220, 235], [220, 240, 255]]);
const tempColor = (c) => ramp((c - 10) / 20, [[60, 90, 200], [60, 190, 200], [90, 200, 120], [240, 210, 90], [230, 90, 60]]);
const waveColor = (m) => ramp(m / 5, [[40, 80, 130], [70, 150, 200], [120, 210, 220], [235, 220, 130], [230, 110, 70]]);
const pressColor = (hpa) => ramp((hpa - 1004) / 28, [[70, 110, 200], [110, 170, 220], [210, 220, 225], [240, 200, 120], [225, 90, 70]]);

// per-metric standings config
const SORTS = {
  corr_time_lost_h: { label: 'corrected time lost', asc: true, polar: true, fmt: v => v == null ? '—' : v.toFixed(2) + ' h' },
  eta_hours: { label: 'optimal time to finish', asc: true, polar: true, fmt: v => v == null ? '—' : (v / 24).toFixed(1) + ' d' },
  dist_to_finish_nm: { label: 'distance to finish', asc: true, polar: false, fmt: v => v == null ? '—' : Math.round(v).toLocaleString() + ' nm' },
  sailed_nm: { label: 'distance sailed', asc: false, polar: false, fmt: v => v == null ? '—' : Math.round(v).toLocaleString() + ' nm' },
};

const state = {
  setup: null, tracks: null, names: {}, land: null,
  weather: null, current: null,          // overlay fields
  standings: [], sortKey: 'corr_time_lost_h', allBoats: false,
  selectedIds: [],                       // ordered, max MAX_SEL; [0] is primary
  boatData: {},                          // id -> { optimal, compare, rolling, loading }
  showWind: false, showCurrent: false, showTemp: false, showWaves: false, showPressure: false,
  showFleet: true, showOptimal: true, showPhysics: true,   // currents+waves on by default
  showTrails: true, trailSec: 36 * 3600,   // comet-tail length behind each boat
  t0: 0, t1: 1, currentTime: 1, playing: false, speedSec: 45,
  windP: [], currentP: [], fleetData: [],
};
const primaryId = () => state.selectedIds[0] ?? null;
const isSel = (id) => state.selectedIds.includes(+id);
const colorOf = (id) => BOAT_COLORS[state.selectedIds.indexOf(+id)] || [150, 160, 165];
// the rolling optimal route whose anchor time is nearest-below the scrub cursor
function activeRoute(rolling, T) {
  const a = rolling?.anchors;
  if (!a || !a.length) return null;
  let pick = a[0];
  for (const x of a) { if (x.at <= T) pick = x; else break; }
  return pick;
}
// route-home = the latest anchor (optimal from the boat's most recent fix); its
// ETA/finish are scrub-independent, matching the HUD's "est. finish" semantics.
function routeHomeAnchor(rolling) {
  const a = rolling?.anchors;
  return a && a.length ? a[a.length - 1] : null;
}
function routeHomeFinish(rolling) {
  const p = routeHomeAnchor(rolling)?.points;
  return p && p.length ? p[p.length - 1][2] : null;
}
function routeHomeEtaDays(rolling) {
  const an = routeHomeAnchor(rolling);
  return an ? an.eta_hours / 24 : null;
}

const deck = new Deck({
  parent: document.getElementById('map'),
  views: new GlobeView({ resolution: 12 }),
  initialViewState: { longitude: -140, latitude: 28, zoom: 1.7, minZoom: 0, maxZoom: 8 },
  controller: true,
  getTooltip: ({ object, layer }) => {
    if (!object) return null;
    if (layer.id === 'fleet') return { text: state.names[object.id] || `Boat ${object.id}` };
    if (layer.id === 'steps' || layer.id === 'crit') {
      const s = object;
      const critHead = layer.id === 'crit' ? `<div style="color:#f6a24a;font-weight:600;margin-bottom:4px">⚑ ${s.reason}</div>` : '';
      return { html: `${critHead}<b>${s.cog}°</b> hdg · <b>${s.sog}</b> kt<br>`
        + `TWA <b>${s.twa}°</b> · TWS <b>${s.tws}</b> kt · TWD ${s.twd}°<br>`
        + `VMG→fin <b>${s.vmg_finish}</b> kt · polar <b>${s.polar_pct ?? '—'}%</b><br>`
        + `${s.dtf_nm.toLocaleString()} nm to finish · ${(s.eta_from_here_h / 24).toFixed(1)} d left`,
        style: { background: '#0c2531', color: '#dceaed', border: '1px solid rgba(150,190,200,.26)', borderRadius: '8px', fontSize: '12px', lineHeight: '1.5' } };
    }
    return null;
  },
});

// ---- geometry helpers ----
function posAt(pts, T) {
  if (!pts || !pts.length || T < pts[0][2]) return null;
  if (T >= pts.at(-1)[2]) return [pts.at(-1)[0], pts.at(-1)[1]];
  for (let i = 0; i < pts.length - 1; i++) {
    const a = pts[i], b = pts[i + 1];
    if (a[2] <= T && T <= b[2]) { const f = (T - a[2]) / (b[2] - a[2] || 1); return [a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f]; }
  }
  return null;
}
const D2R = Math.PI / 180;
function gcNm(a, b) { const p1 = a[1] * D2R, p2 = b[1] * D2R, dp = (b[1] - a[1]) * D2R, dl = (b[0] - a[0]) * D2R;
  return 2 * 3440.065 * Math.asin(Math.sqrt(Math.sin(dp / 2) ** 2 + Math.cos(p1) * Math.cos(p2) * Math.sin(dl / 2) ** 2)); }
function bearing(a, b) { const la1 = a[1] * D2R, la2 = b[1] * D2R, dlo = (b[0] - a[0]) * D2R;
  const y = Math.sin(dlo) * Math.cos(la2), x = Math.cos(la1) * Math.sin(la2) - Math.sin(la1) * Math.cos(la2) * Math.cos(dlo);
  return (Math.atan2(y, x) / D2R + 360) % 360; }
// [lon,lat,at] track -> {cog,sog,pos} at epoch T
function boatNav(track, T) {
  if (!track || track.length < 2) return null;
  T = Math.max(track[0][2], Math.min(track.at(-1)[2], T));
  for (let i = 0; i < track.length - 1; i++) {
    const a = track[i], b = track[i + 1];
    if (a[2] <= T && T <= b[2]) {
      const dt = (b[2] - a[2]) / 3600 || 1e-9, d = gcNm(a, b);
      const f = (T - a[2]) / (b[2] - a[2] || 1);
      return { cog: bearing(a, b), sog: d / dt, pos: [a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f] };
    }
  }
  return null;
}

function sampleField(F, lon, lat) {
  if (!F || lat < F.lat0 || lat > F.lat1 || lon < F.lon0 || lon > F.lon1) return null;
  const gy = ((lat - F.lat0) / (F.lat1 - F.lat0)) * (F.ny - 1), gx = ((lon - F.lon0) / (F.lon1 - F.lon0)) * (F.nx - 1);
  const j = Math.min(Math.floor(gy), F.ny - 2), i = Math.min(Math.floor(gx), F.nx - 2);
  const u = F.u[j * F.nx + i], v = F.v[j * F.nx + i];
  return (u == null || v == null) ? null : [u, v];
}

// ---- particle overlays ----
function seedParticles(n, F) {
  const P = [];
  for (let k = 0; k < n; k++) P.push(respawn({}, F));
  return P;
}
const TRAIL = 9;   // points kept per particle streak
function respawn(p, F) {
  p.lon = F.lon0 + Math.random() * (F.lon1 - F.lon0);
  p.lat = F.lat0 + Math.random() * (F.lat1 - F.lat0);
  p.trail = [[p.lon, p.lat]];
  p.age = Math.random() * 90 | 0; p.max = 120 + (Math.random() * 120 | 0);
  return p;
}
// Advect slowly and keep a short trail per particle, so the flow reads as
// gentle streaks rather than fast dashes — the trail decouples visible streak
// length from the (now small) per-frame step.
function advect(P, F, S, colorFn) {
  const paths = [];
  for (const p of P) {
    const uv = sampleField(F, p.lon, p.lat);
    if (!uv || p.age > p.max) { respawn(p, F); continue; }
    p.lon += (uv[0] * S) / Math.max(0.2, Math.cos(p.lat * Math.PI / 180));
    p.lat += uv[1] * S; p.age++;
    p.trail.push([p.lon, p.lat]);
    if (p.trail.length > TRAIL) p.trail.shift();
    if (p.trail.length > 1) paths.push({ path: p.trail.slice(), c: [...colorFn(Math.hypot(uv[0], uv[1])), 205] });
  }
  return paths;
}

// ---- layer build ----
// Smooth scalar field as small globe-conforming quads. A BitmapLayer draws one
// flat rectangle that punches through the sphere on a GlobeView (chevron
// clipping); many small SolidPolygon cells tessellate onto the curve cleanly.
// Each cell is coloured by the bilinearly-interpolated value at its centre, so
// the coarse grid reads as a continuous gradient.
function scalarField(id, F, arr, colorFn, _r, alpha = 150) {
  if (!F || !arr || !F.nx || !F.ny) return null;
  const UP = 4;                                    // sub-cells per grid cell
  const nx = (F.nx - 1) * UP, ny = (F.ny - 1) * UP;
  const dlon = (F.lon1 - F.lon0) / nx, dlat = (F.lat1 - F.lat0) / ny;
  const bilin = (gx, gy) => {
    const i0 = Math.min(Math.floor(gx), F.nx - 2), fx = gx - i0;
    const j0 = Math.min(Math.floor(gy), F.ny - 2), fy = gy - j0;
    const a = arr[j0 * F.nx + i0], b = arr[j0 * F.nx + i0 + 1],
          c = arr[(j0 + 1) * F.nx + i0], d = arr[(j0 + 1) * F.nx + i0 + 1];
    if (a == null || b == null || c == null || d == null) return null;
    return (a * (1 - fx) + b * fx) * (1 - fy) + (c * (1 - fx) + d * fx) * fy;
  };
  const polys = [];
  for (let cy = 0; cy < ny; cy++) for (let cx = 0; cx < nx; cx++) {
    const v = bilin((cx + 0.5) / UP, (cy + 0.5) / UP);
    if (v == null) continue;
    const lo = F.lon0 + cx * dlon, la = F.lat0 + cy * dlat, c = colorFn(v);
    polys.push({ polygon: [[lo, la], [lo + dlon, la], [lo + dlon, la + dlat], [lo, la + dlat]], c });
  }
  return new SolidPolygonLayer({ id, data: polys, getPolygon: d => d.polygon,
    getFillColor: d => [d.c[0], d.c[1], d.c[2], alpha], stroked: false });
}
function waveArrows() {
  const F = state.current; if (!state.showWaves || !F?.wd) return null;
  const segs = [], S = 0.5;
  for (let j = 0; j < F.ny; j++) for (let i = 0; i < F.nx; i++) {
    const d = F.wd[j * F.nx + i], h = F.wh[j * F.nx + i]; if (d == null || h == null) continue;
    const lat = F.lat0 + (j * (F.lat1 - F.lat0)) / (F.ny - 1), lon = F.lon0 + (i * (F.lon1 - F.lon0)) / (F.nx - 1);
    const br = d * D2R; // travel bearing
    segs.push({ from: [lon, lat], to: [lon + Math.sin(br) * S / Math.cos(lat * D2R), lat + Math.cos(br) * S], c: waveColor(h) });
  }
  // PathLayer (not LineLayer) — LineLayer segments don't render on the GlobeView.
  return new PathLayer({ id: 'wavedir', data: segs, getPath: d => [d.from, d.to],
    getColor: d => [d.c[0], d.c[1], d.c[2], 220], getWidth: 1.5, widthUnits: 'pixels', capRounded: true });
}
function trips(id, data, color, width, trail) {
  return new TripsLayer({ id, data, getPath: d => d.path, getTimestamps: d => d.ts, getColor: color, getWidth: width,
    widthUnits: 'pixels', capRounded: true, jointRounded: true,
    trailLength: trail ?? (state.t1 - state.t0), currentTime: state.currentTime - state.t0, fadeTrail: true });
}

function render(windSegs = [], curSegs = []) {
  const m = state.setup?.marks || [];
  const layers = [
    new SolidPolygonLayer({ id: 'ocean', data: [[[-180, 90], [0, 90], [180, 90], [180, -90], [0, -90], [-180, -90]]],
      getPolygon: d => d, stroked: false, filled: true, getFillColor: C.ocean }),
    state.land && new GeoJsonLayer({ id: 'land', data: state.land, filled: true, stroked: true,
      getFillColor: C.land, getLineColor: C.landEdge, lineWidthMinPixels: 0.5 }),
    state.showPressure && scalarField('pressure', state.weather, state.weather?.pressure, pressColor, 0, 120),
    state.showTemp && scalarField('temp', state.current, state.current?.sst, tempColor, 0, 150),
    state.showWaves && scalarField('waves', state.current, state.current?.wh, waveColor, 0, 140),
    waveArrows(),
    curSegs.length && new PathLayer({ id: 'current', data: curSegs, getPath: d => d.path, getColor: d => d.c, getWidth: 2, widthUnits: 'pixels', capRounded: true, jointRounded: true }),
    windSegs.length && new PathLayer({ id: 'wind', data: windSegs, getPath: d => d.path, getColor: d => d.c, getWidth: 1.6, widthUnits: 'pixels', capRounded: true, jointRounded: true }),
    m.length && new PathLayer({ id: 'course', data: [{ path: m.map(x => [x.lon, x.lat]) }], getPath: d => d.path, getColor: [200, 220, 225, 80], getWidth: 1.3, widthUnits: 'pixels' }),
  ];
  const trail = state.showTrails ? state.trailSec : null;
  if (state.showFleet && state.fleetData.length) layers.push(trips('fleet', state.fleetData, [...C.fleet, 150], 1.3, trail));

  const pid = primaryId();
  for (const id of state.selectedIds) {
    const bc = colorOf(id), isPrimary = id === pid, bd = state.boatData[id] || {};
    const track = state.tracks?.[id];
    if (track?.length > 1) layers.push(trips('actual-' + id,
      [{ path: track.map(p => [p[0], p[1]]), ts: track.map(p => p[2] - state.t0) }], bc, isPrimary ? 3 : 2.2, trail));
    // rolling "optimal from here": the precomputed anchor nearest-below the cursor,
    // dashed to read as the hypothetical line vs the solid actual track. When the
    // physics toggle is on, dim the wind-only line and overlay the brighter
    // full-physics (current+waves) line so the delta is visible.
    if (state.showOptimal) {
      const ar = activeRoute(bd.rolling, state.currentTime);
      if (ar?.points?.length > 1) layers.push(new PathLayer({ id: 'roll-' + id,
        data: [{ path: ar.points.map(p => [p[0], p[1]]) }], getPath: d => d.path,
        getColor: [...bc, state.showPhysics ? 95 : 225], getWidth: isPrimary ? 2.4 : 1.8, widthUnits: 'pixels',
        extensions: [dashExt], getDashArray: [7, 4], dashJustified: true }));
      if (state.showPhysics) {
        const ap = activeRoute(bd.rollingPhysics, state.currentTime);
        const wc = bc.map(c => Math.round(c + (255 - c) * 0.45));  // whitened boat hue — pops vs the dim wind line
        if (ap?.points?.length > 1) layers.push(new PathLayer({ id: 'rollphys-' + id,
          data: [{ path: ap.points.map(p => [p[0], p[1]]) }], getPath: d => d.path,
          getColor: [...wc, 245], getWidth: isPrimary ? 3 : 2.2, widthUnits: 'pixels',
          extensions: [dashExt], getDashArray: [3, 3], dashJustified: true }));
      }
    }
    // the primary boat keeps the ERA5 hindsight line + per-step hover / critical
    // points — the latter now ride the ACTIVE rolling anchor, so they move with
    // the scrub cursor instead of being pinned to the T=now route.
    if (isPrimary) {
      const op = bd.compare?.optimal_pts;
      if (op?.length > 1) layers.push(trips('opt-hindsight',
        [{ path: op.map(p => [p[1], p[0]]), ts: op.map(p => p[2] - state.t0) }], C.optimal, 2.4));
      // crit/hover follow the headline line — physics when the toggle is on
      const ar = activeRoute(state.showPhysics && bd.rollingPhysics ? bd.rollingPhysics : bd.rolling, state.currentTime);
      const steps = ar?.steps || [];
      if (steps.length) layers.push(new ScatterplotLayer({ id: 'steps', data: steps, pickable: true,
        getPosition: d => [d.lon, d.lat], getRadius: 7, radiusUnits: 'pixels', getFillColor: [0, 0, 0, 0], stroked: false }));
      const crit = (ar?.critical || []).map(i => steps[i]).filter(Boolean);
      if (crit.length) layers.push(new ScatterplotLayer({ id: 'crit', data: crit, pickable: true,
        getPosition: d => [d.lon, d.lat], getRadius: 7, radiusUnits: 'pixels', filled: false, stroked: true,
        getLineColor: [246, 132, 74, 255], lineWidthUnits: 'pixels', getLineWidth: 2.5, radiusMinPixels: 6 }));
    }
  }

  // boat markers = hull icons oriented to each boat's heading; dots for the
  // non-boat markers (optimal position, start, finish).
  const boats = [], dots = [];
  if (state.showFleet) for (const [id, pts] of Object.entries(state.tracks || {})) {
    if (isSel(id)) continue;
    const nav = boatNav(pts, state.currentTime);
    if (nav) boats.push({ p: nav.pos, c: [...C.fleet, 235], szDeg: 0.16, cog: nav.cog });
  }
  for (const id of state.selectedIds) {
    const track = state.tracks?.[id]; if (!track) continue;
    const nav = boatNav(track, state.currentTime);
    if (nav) boats.push({ p: nav.pos, c: [...colorOf(id), 255], szDeg: id === primaryId() ? 0.34 : 0.26, cog: nav.cog });
  }
  const pcmp = state.boatData[primaryId()]?.compare;
  if (pcmp?.optimal_pts?.length) { const p = posAt(pcmp.optimal_pts.map(x => [x[1], x[0], x[2]]), state.currentTime); if (p) dots.push({ p, c: C.optimal, r: 5 }); }
  if (m.length) { dots.push({ p: [m[0].lon, m[0].lat], c: C.start, r: 5 }); dots.push({ p: [m.at(-1).lon, m.at(-1).lat], c: C.finish, r: 5 }); }
  layers.push(new ScatterplotLayer({ id: 'marks', data: dots, getPosition: d => d.p, getFillColor: d => d.c, getRadius: d => d.r, radiusUnits: 'pixels', stroked: true, getLineColor: [5, 18, 26], lineWidthMinPixels: 1.5 }));
  layers.push(new SolidPolygonLayer({ id: 'boats',
    data: boats.map(b => ({ poly: boatTriangle(b.p[1], b.p[0], b.cog || 0, b.szDeg), c: b.c })),
    getPolygon: d => d.poly, getFillColor: d => d.c, stroked: false }));

  deck.setProps({ layers: layers.filter(Boolean) });
}

// ---- animation loop ----
let last = 0;
function frame(ts) {
  const anim = state.playing || state.showWind || state.showCurrent;
  if (state.playing && last) {
    const span = state.t1 - state.t0, t = state.currentTime + ((ts - last) / 1000) * (span / state.speedSec);
    if (t >= state.t1) { state.currentTime = state.t1; state.playing = false; document.getElementById('play').textContent = '▶'; } // stop at latest data
    else state.currentTime = t;
    fmtClock(); updateHUD();
  }
  last = ts;
  // seed particles lazily so they show whenever the overlay is on and its field
  // is loaded — independent of which overlay triggered the fetch (toggle order).
  if (state.showWind && state.weather && !state.windP.length) state.windP = seedParticles(1400, state.weather);
  if (state.showCurrent && state.current && !state.currentP.length) state.currentP = seedParticles(900, state.current);
  // ~1/20th the previous advection speed — a gentle drift, not a frenetic rush.
  const windSegs = state.showWind && state.weather ? advect(state.windP, state.weather, 0.005, windColor) : [];
  const curSegs = state.showCurrent && state.current ? advect(state.currentP, state.current, 0.045, currentColor) : [];
  if (anim || state._dirty) { render(windSegs, curSegs); state._dirty = false; }
  const dbg = document.getElementById('dbg');
  if (dbg) dbg.textContent = `wx:${!!state.weather} windP:${state.windP.length} wSegs:${windSegs.length} · cur:${!!state.current} curP:${state.currentP.length} cSegs:${curSegs.length} · anim:${anim}`;
  requestAnimationFrame(frame);
}
const invalidate = () => { state._dirty = true; };

// ---- timeline ----
function fmtClock() {
  const d = new Date(state.currentTime * 1000), iso = d.toISOString().replace('T', ' ').slice(5, 16);
  document.getElementById('clock').textContent = state.currentTime >= state.t1 - 1 ? `${iso}Z · latest` : `${iso}Z`;
  document.getElementById('scrub').value = String(Math.round(((state.currentTime - state.t0) / (state.t1 - state.t0)) * 1000));
}
function setTime(t) { state.currentTime = Math.max(state.t0, Math.min(state.t1, t)); fmtClock(); updateHUD(); invalidate(); }

function updateHUD() {
  const pid = primaryId();
  const boat = state.standings.find(r => r.boat_id === pid);
  const track = state.tracks?.[pid];
  document.getElementById('hud-boat').textContent = boat ? boat.boat : '—';
  document.getElementById('hud-sub').textContent = boat ? (boat.division || boat.model || '') : '';
  const shl = document.querySelector('#sheet-handle .sh-label');
  if (shl) shl.textContent = state.selectedIds.length > 1
    ? `${state.selectedIds.length} boats` : (boat ? boat.boat : 'Controls');
  const nav = boatNav(track, state.currentTime);
  const fin = state.setup?.marks?.at(-1);
  let dtf = null, prog = null;
  if (nav && fin) { dtf = gcNm(nav.pos, [fin.lon, fin.lat]); prog = Math.max(0, Math.min(100, ((state.courseLen - dtf) / state.courseLen) * 100)); }
  const set = (id, v) => document.getElementById(id).textContent = v;
  set('h-cog', nav ? Math.round(nav.cog) + '°' : '—');
  set('h-sog', nav ? nav.sog.toFixed(1) : '—');
  set('h-dtf', dtf != null ? Math.round(dtf).toLocaleString() : '—');
  set('h-prog', prog != null ? Math.round(prog) + '%' : '—');
  const fa = state.boatData[pid]?.optimal?.finish_at;
  set('h-etf', fa ? new Date(fa * 1000).toISOString().replace('T', ' ').slice(0, 16) + 'Z' : '—');
  // physics est. finish (route-home with current+waves), shown only when the toggle is on
  const wrap = document.getElementById('h-etf-phys-wrap');
  if (wrap) {
    const bdp = state.boatData[pid];
    if (state.showPhysics && boat?.has_polar) {
      wrap.style.display = '';
      const pf = routeHomeFinish(bdp?.rollingPhysics);
      set('h-etf-phys', pf ? new Date(pf * 1000).toISOString().replace('T', ' ').slice(0, 16) + 'Z'
        : (bdp?.rollingPhysics == null ? '…' : '—'));
    } else {
      wrap.style.display = 'none';
    }
  }
  // freshness: the boat's most recent position fix and how long ago it reported
  const lastAt = track && track.length ? track.at(-1)[2] : null;
  set('h-lastfix', lastAt ? new Date(lastAt * 1000).toISOString().replace('T', ' ').slice(0, 16) + 'Z' : '—');
  set('h-lastago', lastAt ? agoStr(lastAt) : '');
}

function agoStr(epoch) {
  const s = Date.now() / 1000 - epoch;
  if (s < 90) return ' · just now';
  const h = s / 3600;
  if (h < 1) return ` · ${Math.round(s / 60)}m ago`;
  if (h < 48) return ` · ${Math.round(h)}h ago`;
  return ` · ${Math.round(h / 24)}d ago`;
}

// ---- standings + boat panel ----
function fillStandings() {
  const el = document.getElementById('leaderboard');
  const cfg = SORTS[state.sortKey];
  let rows = state.standings.slice();
  rows.sort((a, b) => {
    const av = a[state.sortKey], bv = b[state.sortKey];
    if (av == null && bv == null) return 0; if (av == null) return 1; if (bv == null) return -1;
    return cfg.asc ? av - bv : bv - av;
  });
  const vals = rows.map(r => r[state.sortKey]).filter(v => v != null);
  const max = Math.max(...vals, 0.01), min = Math.min(...vals, 0);
  const color = (v) => v == null ? 'var(--muted)' : (cfg.asc ? (v - min) / (max - min) < 0.4 : (v - min) / (max - min) > 0.6) ? 'var(--good)' : 'var(--mid)';
  el.innerHTML = rows.map((r, i) => {
    const v = r[state.sortKey], w = v == null ? 6 : Math.max(8, ((cfg.asc ? (max - v) : (v - min)) / (max - min || 1)) * 100);
    const sel = isSel(r.boat_id);
    const chip = sel ? `<span class="chip" style="background:rgb(${colorOf(r.boat_id).join(',')});width:8px;height:8px;border-radius:2px;display:inline-block;margin-right:5px"></span>` : '';
    return `<div class="row${sel ? ' sel' : ''}" data-id="${r.boat_id}">
      <span class="rk">${i + 1}</span>
      <span class="bar"><i style="width:${w}%;background:${color(v)}"></i></span>
      <span class="v metric" style="color:${color(v)}">${cfg.fmt(v)}</span>
    </div>
    <div style="font-size:12px;color:var(--muted);margin:-2px 0 4px 25px">${chip}${r.boat}${boatTag(r)}${physTag(r)}</div>`;
  }).join('');
  el.querySelectorAll('.row').forEach(row => row.onclick = () => toggleBoat(+row.dataset.id));
  fillBoatSelect(rows);
}
function boatTag(r) {
  if (!r.has_polar) return ' · no polar';
  if (r.not_started) return ' · not started';
  if (r.approx) return ` · ~approx (${r.approx_class})`;
  return '';
}
// physics route-home ETA for a selected boat, shown in standings when the toggle
// is on (only selected boats have it computed).
function physTag(r) {
  if (!state.showPhysics || !isSel(r.boat_id)) return '';
  const bd = state.boatData[r.boat_id];
  if (!bd || bd.rollingPhysics === undefined) return '';
  if (bd.rollingPhysics == null) return ` · <span style="color:var(--muted)">+phys …</span>`;
  const d = routeHomeEtaDays(bd.rollingPhysics);
  return d != null ? ` · <span style="color:var(--optimal)">+phys ${d.toFixed(1)}d ETA</span>` : '';
}
function fillBoatSelect(rows) {
  const sel = document.getElementById('boatsel');
  sel.innerHTML = `<option value="">＋ add a boat…</option>`
    + rows.map(r => `<option value="${r.boat_id}"${isSel(r.boat_id) ? ' disabled' : ''}>${r.boat}${boatTag(r)}</option>`).join('');
  sel.value = '';
}

function boatMetricsRow(id) {
  const bd = state.boatData[id] || {}, c = bd.compare;
  const boat = state.standings.find(r => r.boat_id === id);
  const col = colorOf(id);
  const chip = `<span class="chip" style="background:rgb(${col.join(',')})"></span>`;
  const name = `${chip}${boat?.boat || state.names[id] || 'Boat ' + id}${id === primaryId() ? ' <small style="color:var(--muted);font-weight:400">· primary</small>' : ''}`;
  const rm = `<span class="mx" data-id="${id}" title="remove">×</span>`;
  const wrap = (inner, pri) => `<div class="mrow${pri ? ' pri' : ''}">${inner}${rm}</div>`;
  const pri = id === primaryId();
  if (boat && !boat.has_polar) return wrap(`<div class="mname">${name}</div><div class="l">no ORR polar — actual track only · ${Math.round(boat.dist_to_finish_nm).toLocaleString()} nm to finish</div>`, pri);
  if (bd.loading) return wrap(`<div class="mname">${name}</div><div class="l"><span class="spinner"></span> routing…</div>`, pri);
  if (c && c.not_started) return wrap(`<div class="mname">${name}</div><div class="l">⏱ staged — division hasn't started yet</div>`, pri);
  if (c && !c.error) {
    const roll = activeRoute(bd.rolling, state.currentTime);
    const eta = bd.rolling === undefined ? '…' : (roll ? (roll.eta_hours / 24).toFixed(1) + 'd' : '—');
    let etaCells = `<span><b>${eta}</b> opt→fin</span>`;
    if (state.showPhysics) {
      const rp = activeRoute(bd.rollingPhysics, state.currentTime);
      const etap = bd.rollingPhysics == null ? '…' : (rp ? (rp.eta_hours / 24).toFixed(1) + 'd' : '—');
      etaCells += `<span title="with current + waves"><b>${etap}</b> +phys</span>`;
    }
    return wrap(`<div class="mname">${name}</div><div class="mstats">`
      + `<span><b>${c.time_lost_hours?.toFixed(1) ?? '—'}</b> h lost</span>`
      + `<span><b>${c.corrected_time_lost_hours?.toFixed(2) ?? '—'}</b> h corr</span>`
      + `<span><b>${c.max_divergence_nm?.toFixed(1) ?? '—'}</b> nm div</span>`
      + etaCells
      + `</div>`, pri);
  }
  return wrap(`<div class="mname">${name}</div><div class="l">—</div>`, pri);
}

function fmtMetrics() {
  const el = document.getElementById('metrics');
  if (!state.selectedIds.length) {
    el.innerHTML = `<div class="m full"><div class="l">Select up to ${MAX_SEL} boats to compare — click rows in the standings.</div></div>`;
    return;
  }
  const rows = state.selectedIds.map(boatMetricsRow).join('');
  // ERA5 provenance note, shown once for the primary boat's hindsight line.
  const c = state.boatData[primaryId()]?.compare;
  let note = '';
  if (c && !c.error && c.forecast_frac > 0) {
    const pct = Math.round(c.forecast_frac * 100);
    const d = c.hindsight_horizon ? new Date(c.hindsight_horizon * 1000).toISOString().slice(0, 10) : null;
    const body = pct >= 100 ? 'this window is still forecast-backed (IFS)' : `hindsight beyond ${d} uses forecast (IFS)`;
    note = `<div class="m full"><div class="l">ⓘ ERA5 lags ~5 days: ${body}; ${pct}% of the primary's optimal line is forecast, not settled reanalysis.</div></div>`;
  }
  const approx = state.selectedIds.some(id => state.standings.find(r => r.boat_id === id)?.approx)
    ? `<div class="m full"><div class="l">⚠ ~ = approximated polar (no ORR cert); corrected time uses YB handicap.</div></div>` : '';
  el.innerHTML = rows + note + approx;
  el.querySelectorAll('.mx').forEach(x => x.onclick = (e) => { e.stopPropagation(); toggleBoat(+x.dataset.id); });
}

// add/remove a boat from the compared set (cap MAX_SEL); load its data lazily
async function toggleBoat(id) {
  id = +id;
  if (isSel(id)) {
    state.selectedIds = state.selectedIds.filter(x => x !== id);
    delete state.boatData[id];
  } else {
    if (state.selectedIds.length >= MAX_SEL) state.selectedIds.shift();  // drop oldest
    state.selectedIds.push(id);
    loadBoatData(id);
  }
  fillStandings(); fmtMetrics(); updateHUD(); invalidate();
}

// ---- compute progress indicator ----
// Polls what the server is warming (rolling/compare/optimal) and how far along,
// so the user sees exactly what's being calculated instead of a silent wait.
function pollComputeStatus() {
  fetch('/api/compute_status').then(r => r.json()).then(d => {
    const el = document.getElementById('compute-status');
    if (!el) return;
    const act = d.active || [];
    if (!act.length) { el.style.display = 'none'; el.innerHTML = ''; return; }
    el.style.display = 'flex';
    const shown = act.slice(0, 3);
    let html = shown.map(a => {
      const pct = a.total ? Math.round(100 * a.done / a.total) : 0;
      const meter = a.total > 1
        ? `<span class="cs-bar"><i style="width:${pct}%"></i></span><span class="cs-pct">${a.done}/${a.total}</span>`
        : '';
      return `<div class="cs-row"><span class="spinner"></span><span>Calculating · ${a.label}</span>${meter}</div>`;
    }).join('');
    if (act.length > shown.length) html += `<div class="cs-row"><span>+ ${act.length - shown.length} more queued…</span></div>`;
    el.innerHTML = html;
  }).catch(() => {});
}

const sleep = (ms) => new Promise(r => setTimeout(r, ms));
// heavy endpoints return 202 {status:'computing'} while warming server-side;
// poll until the real payload lands so a request never blocks and the client
// just waits on a lightweight cache lookup (mobile-friendly).
async function fetchWarm(url, { tries = 240, delay = 3000 } = {}) {
  for (let i = 0; i < tries; i++) {
    let res;
    try { res = await fetch(url); } catch { await sleep(delay); continue; }
    if (res.status === 202) { await sleep(delay); continue; }
    let j = null; try { j = await res.json(); } catch { return null; }
    if (j && j.status === 'computing') { await sleep(delay); continue; }
    return j;
  }
  return null;
}

async function loadBoatData(id) {
  const boat = state.standings.find(r => r.boat_id === id);
  state.boatData[id] = { loading: !!(boat && boat.has_polar) };
  if (!boat || !boat.has_polar) { fmtMetrics(); invalidate(); return; }
  fmtMetrics(); invalidate();
  // each resolves independently as the server warms it (concurrency-capped),
  // updating the panel/map incrementally. compare drives the metrics, so the
  // row appears as soon as it lands; the slower rolling ETA fills in after.
  const bd = state.boatData[id];
  const upd = () => { if (isSel(id)) { fmtMetrics(); updateHUD(); invalidate(); } };
  bd.optimal = bd.compare = bd.rolling = undefined;
  fetchWarm(`/api/races/${RACE}/boats/${id}/compare?mode=era5`).then(v => { if (isSel(id)) { bd.compare = v; bd.loading = false; upd(); } });
  fetchWarm(`/api/races/${RACE}/boats/${id}/rolling?physics=wind`).then(v => { if (isSel(id)) { bd.rolling = v; upd(); } });
  fetchWarm(`/api/races/${RACE}/boats/${id}/optimal?mode=gfs&origin=current`).then(v => { if (isSel(id)) { bd.optimal = v; upd(); } });
  if (state.showPhysics) fetchRollingPhysics(id);
}

// full-physics rolling (current+waves) — fetched lazily, only when the toggle is on
function fetchRollingPhysics(id) {
  const bd = state.boatData[id];
  if (!bd || bd.rollingPhysics !== undefined) return;
  const boat = state.standings.find(r => r.boat_id === id);
  if (boat && !boat.has_polar) return;
  bd.rollingPhysics = null;  // mark in-flight
  fetchWarm(`/api/races/${RACE}/boats/${id}/rolling?physics=full`).then(v => {
    if (isSel(id)) { bd.rollingPhysics = v; fmtMetrics(); fillStandings(); updateHUD(); invalidate(); }
  });
}

function standingsQuery() {
  const v = document.getElementById('divsel').value;
  if (v === 'all') return '/standings?all_boats=true';
  if (v === 'polar') return '/standings';
  return `/standings?all_boats=true&division=${encodeURIComponent(v)}`;
}
async function loadStandings() {
  state.standings = await API(standingsQuery());
  // a division/class filter scopes the comparison too: drop any selected boat
  // that's no longer in the filtered list.
  const present = new Set(state.standings.map(r => r.boat_id));
  const kept = state.selectedIds.filter(id => present.has(id));
  if (kept.length !== state.selectedIds.length) {
    state.selectedIds.filter(id => !present.has(id)).forEach(id => delete state.boatData[id]);
    state.selectedIds = kept;
  }
  fillStandings();
  if (!state.selectedIds.length && !new URLSearchParams(location.search).get('boat')) {
    // first load defaults to Turbo Camper (if it's in the current filter); later
    // loads (division changes) just fall back to the top ranked boat with a polar.
    const pref = !state.autoSelected
      && state.standings.find(r => r.boat === DEFAULT_BOAT && r.has_polar);
    const first = pref || state.standings.find(r => r.has_polar) || state.standings[0];
    state.autoSelected = true;
    if (first) toggleBoat(first.boat_id);
  } else {
    fmtMetrics(); updateHUD(); invalidate();
  }
}

// ---- overlay toggles ----
function overlay(id, key, fetchKey, onNeed) {
  document.getElementById(id).onchange = e => {
    state[key] = e.target.checked;
    if (e.target.checked && fetchKey && !state[fetchKey]) onNeed();
    invalidate();
  };
}

// ---- boot ----
async function boot() {
  const [setup, tracks, land] = await Promise.all([API('/setup'), API('/tracks'), fetch('./land.geojson').then(r => r.json())]);
  state.setup = setup; state.tracks = tracks; state.land = land;
  setup.boats.forEach(b => { state.names[b.boat_id] = b.name; });

  let t0 = Infinity, t1 = 0;
  for (const p of Object.values(tracks)) if (p.length) { t0 = Math.min(t0, p[0][2]); t1 = Math.max(t1, p.at(-1)[2]); }
  state.t0 = t0; state.t1 = t1; state.currentTime = t1;
  // TripsLayer timestamps are RELATIVE to t0 — absolute epochs (~1.78e9) lose
  // precision as float32 on the GPU and the trail head drifts off currentTime.
  state.fleetData = Object.entries(tracks).filter(([, p]) => p.length > 1)
    .map(([id, p]) => ({ id: +id, path: p.map(x => [x[0], x[1]]), ts: p.map(x => x[2] - t0) }));
  // course length (great-circle sum of marks) for the % complete readout
  const mk = setup.marks; state.courseLen = 0;
  for (let i = 0; i < mk.length - 1; i++) state.courseLen += gcNm([mk[i].lon, mk[i].lat], [mk[i + 1].lon, mk[i + 1].lat]);

  // division filter
  const divsel = document.getElementById('divsel');
  const divs = await API('/divisions');
  divsel.innerHTML = `<option value="polar">Ranked fleet · polars (${setup.boats.filter(b => b.has_polar).length})</option>`
    + `<option value="all">All boats (${setup.boats.length})</option>`
    + divs.map(d => `<option value="${d.division}">${d.division.replace(/ - .*Division/, '')} (${d.count})</option>`).join('');
  divsel.onchange = () => loadStandings();

  document.getElementById('racemeta').textContent = `${setup.title} · SF → Kaneohe · ${setup.boats.length} boats`;
  document.getElementById('foot').innerHTML = `Tracks: YB (decoded). Optimal: weatherrouting isochrones on time-evolving GFS/ERA5. Auto-refreshing.`;

  document.getElementById('boatsel').onchange = e => { if (e.target.value) toggleBoat(+e.target.value); };
  document.getElementById('sortsel').onchange = e => { state.sortKey = e.target.value; fillStandings(); };
  document.getElementById('t-fleet').onchange = e => { state.showFleet = e.target.checked; invalidate(); };
  document.getElementById('t-optimal').onchange = e => { state.showOptimal = e.target.checked; invalidate(); };
  document.getElementById('t-physics').onchange = e => {
    state.showPhysics = e.target.checked;
    if (e.target.checked) state.selectedIds.forEach(fetchRollingPhysics);
    fmtMetrics(); fillStandings(); updateHUD(); invalidate();
  };

  overlay('t-wind', 'showWind', 'weather', () => API('/weather?mode=gfs').then(w => { if (!w.detail) { state.weather = w; state.windP = seedParticles(1400, w); } }));
  overlay('t-current', 'showCurrent', 'current', () => API('/current').then(w => { if (!w.detail) { state.current = w; state.currentP = seedParticles(900, w); } }));
  const needCurrent = () => API('/current').then(w => { if (!w.detail) { state.current = w; if (!state.currentP.length) state.currentP = seedParticles(900, w); } });
  const needWeather = () => API('/weather?mode=gfs').then(w => { if (!w.detail) state.weather = w; });
  overlay('t-temp', 'showTemp', 'current', needCurrent);
  overlay('t-waves', 'showWaves', 'current', needCurrent);
  overlay('t-pressure', 'showPressure', 'weather', needWeather);

  const play = document.getElementById('play');
  play.onclick = () => { state.playing = !state.playing; play.textContent = state.playing ? '❚❚' : '▶'; if (state.playing && state.currentTime >= state.t1 - 1) setTime(state.t0); };
  document.getElementById('scrub').oninput = e => { state.playing = false; play.textContent = '▶'; setTime(state.t0 + (e.target.value / 1000) * (state.t1 - state.t0)); };
  document.getElementById('speed').onchange = e => { state.speedSec = +e.target.value; };

  const cs = document.createElement('div'); cs.id = 'compute-status';
  document.body.appendChild(cs);
  pollComputeStatus(); setInterval(pollComputeStatus, 1500);

  // mobile bottom-sheet: tap the handle to expand/collapse
  document.getElementById('sheet-handle').onclick = () =>
    document.getElementById('panel').classList.toggle('open');

  fmtClock(); invalidate(); requestAnimationFrame(frame);
  await loadStandings();

  // deep-link / shareable state: ?overlays=wind,waves&boat=38&t=0.5
  const q = new URLSearchParams(location.search);
  const ov = { wind: 't-wind', current: 't-current', temp: 't-temp', waves: 't-waves', pressure: 't-pressure' };
  (q.get('overlays') || '').split(',').filter(Boolean).forEach(name => {
    const el = document.getElementById(ov[name]);
    if (el) { el.checked = true; el.dispatchEvent(new Event('change')); }
  });
  if (q.get('physics')) { const el = document.getElementById('t-physics'); el.checked = true; el.dispatchEvent(new Event('change')); }
  if (q.get('sheet')) document.getElementById('panel').classList.add('open');
  if (q.get('zoom')) deck.setProps({ initialViewState: { longitude: +(q.get('lon') || -130), latitude: +(q.get('lat') || 33), zoom: +q.get('zoom'), minZoom: 0, maxZoom: 8 } });
  if (q.get('boat')) { state.selectedIds = []; state.boatData = {}; toggleBoat(+q.get('boat')); }
  if (q.get('t') != null) setTime(state.t0 + Math.max(0, Math.min(1, +q.get('t'))) * (state.t1 - state.t0));
  if (q.get('debug')) {
    const d = document.createElement('div'); d.id = 'dbg';
    d.style.cssText = 'position:fixed;bottom:80px;left:360px;z-index:99;background:#000a;color:#0f8;font:12px monospace;padding:6px 10px;border-radius:6px';
    document.body.appendChild(d);
  }
}
boot();
