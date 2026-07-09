# ---- build the deck.gl frontend ----
FROM node:20-alpine AS frontend
WORKDIR /fe
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

# ---- runtime: FastAPI + routing/weather, serves the built SPA ----
FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app

COPY requirements.txt ./
RUN pip install -r requirements.txt

COPY paccup/ ./paccup/
COPY scripts/ ./scripts/
COPY tools/ ./tools/

# Static input data baked to /app/seed; an initContainer copies it onto the PVC
# so the fleet polars + a positions seed survive on first boot, then the app's
# mutable data (positions.db, caches, archive) lives on the volume.
COPY data/fleet/ ./seed/fleet/
COPY data/fleet_index.json ./seed/fleet_index.json
COPY data/surf_calibration.json ./seed/surf_calibration.json
COPY data/positions.db ./seed/positions.db

# built SPA (paccup/api.py mounts frontend/dist at /)
COPY --from=frontend /fe/dist ./frontend/dist

EXPOSE 8000
CMD ["uvicorn", "paccup.api:app", "--host", "0.0.0.0", "--port", "8000", "--log-level", "warning"]
