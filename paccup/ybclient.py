"""Fetch RaceSetup / leaderboard / AllPositions3 from the YB CDN.

There is no official public YB API; these are the endpoints the yb.tl viewer
itself hits, keyed by race code (e.g. ``paccup2026``). The paths can shift
between race cycles — if a fetch 404s, re-inspect the viewer's network traffic
and update :data:`BASE`.

Etiquette (see project README): this is an unofficial feed. Pucks report every
~15-60 min, so frequent polling buys nothing. This client therefore:

* caches every response on disk and sends conditional requests
  (``If-None-Match`` / ``If-Modified-Since``) so unchanged data returns 304 and
  costs nothing;
* refuses to re-hit an endpoint more often than ``min_interval`` seconds,
  serving the cached copy instead.

Stdlib only (urllib) to keep the ingest path dependency-free.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Optional

BASE = "https://cf.yb.tl"
# Live pucks report every ~15-60 min; 600 s is already generous polling.
DEFAULT_MIN_INTERVAL = 600
USER_AGENT = "paccup-router/0.1 (personal race-analysis; contact via project repo)"


@dataclass
class Fetched:
    """Result of a fetch: the bytes plus whether they came from the network."""

    body: bytes
    from_cache: bool
    status: int  # 200 fresh, 304 not-modified (served from cache), 0 cache-only


class YBClient:
    def __init__(self, race: str, cache_dir: str, min_interval: int = DEFAULT_MIN_INTERVAL):
        self.race = race
        self.cache_dir = cache_dir
        self.min_interval = min_interval
        os.makedirs(cache_dir, exist_ok=True)

    # -- public resource helpers ------------------------------------------
    def race_setup(self) -> dict:
        return json.loads(self._get(f"/JSON/{self.race}/RaceSetup", "RaceSetup").body)

    def leaderboard(self) -> dict:
        return json.loads(self._get(f"/JSON/{self.race}/leaderboard", "leaderboard").body)

    def all_positions(self) -> bytes:
        return self._get(f"/BIN/{self.race}/AllPositions3", "AllPositions3.bin").body

    # -- caching fetch core -----------------------------------------------
    def _paths(self, name: str):
        body = os.path.join(self.cache_dir, name)
        meta = os.path.join(self.cache_dir, name + ".meta.json")
        return body, meta

    def _get(self, path: str, name: str) -> Fetched:
        body_path, meta_path = self._paths(name)
        meta = {}
        if os.path.exists(meta_path):
            with open(meta_path) as f:
                meta = json.load(f)

        have_cache = os.path.exists(body_path)
        age = time.time() - meta.get("fetched_at", 0)
        if have_cache and age < self.min_interval:
            # Too soon to poll again — serve the cache untouched.
            with open(body_path, "rb") as f:
                return Fetched(body=f.read(), from_cache=True, status=0)

        req = urllib.request.Request(BASE + path, headers={"User-Agent": USER_AGENT})
        if have_cache and meta.get("etag"):
            req.add_header("If-None-Match", meta["etag"])
        if have_cache and meta.get("last_modified"):
            req.add_header("If-Modified-Since", meta["last_modified"])

        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read()
                new_meta = {
                    "fetched_at": time.time(),
                    "etag": resp.headers.get("ETag"),
                    "last_modified": resp.headers.get("Last-Modified"),
                    "url": BASE + path,
                }
                with open(body_path, "wb") as f:
                    f.write(body)
                with open(meta_path, "w") as f:
                    json.dump(new_meta, f)
                return Fetched(body=body, from_cache=False, status=200)
        except urllib.error.HTTPError as e:
            if e.code == 304 and have_cache:
                meta["fetched_at"] = time.time()
                with open(meta_path, "w") as f:
                    json.dump(meta, f)
                with open(body_path, "rb") as f:
                    return Fetched(body=f.read(), from_cache=True, status=304)
            raise
