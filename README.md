# Map Lab

[🇵🇱 Polski / Polish](./README.pl.md) · **Live demo:** [maplab.robertlacheta.pl](https://maplab.robertlacheta.pl)

A source-aware geospatial data provider for Steel Sentinel v2 and other GIS consumers. Map Lab fetches, normalizes, caches, validates, and scores public infrastructure layers for a chosen Area of Interest (AOI), exposing versioned GeoJSON/API contracts, readiness metadata, and an offline-capable MapLibre/PMTiles inspection preview.

## License

This is a source-available portfolio repository, not open source. The code is licensed under [PolyForm Strict 1.0.0](./LICENSE): noncommercial and educational use is permitted, while redistribution, modification, and commercial use are not. The [Portfolio Evaluation Exception](./PORTFOLIO_EVALUATION_EXCEPTION.md) additionally permits prospective employers and recruiters to inspect, clone, and run the project locally solely to evaluate Robert Lacheta's candidacy.

This licence applies to the project's original code, documentation, and project-authored review fixtures. Third-party data retains its own terms; see [Data licensing and attribution](./DATA_LICENSES.md).

## What it does

Map Lab focuses on the upstream provider boundary so downstream GIS clients (starting with Steel Sentinel v2) can request source-aware infrastructure data without owning Overpass queries, tagging rules, caching, or data-readiness logic:

- **11 infrastructure domains**: 9 required (`power`, `emergency`, `public`, `transport`, `bridges`, `water`, `gas`, `sewer`, `industrial`) plus 2 optional (`telecom`, `district_heating`), with explicit source-gap reporting instead of silent empty layers.
- **Bounded AOI selection**: point/radius or deterministic Polish administrative selections (PRG voivodeships, counties, and gminas).
- **Cache-first provider contracts**: canonical `provider_geojson/v1` layers, checksum-verified `provider_domain_pack/v2` packs, and `provider_multi_domain_export/v2` multi-domain exports.
- **Validation, readiness & review**: versioned data-quality rules, confidence/readiness metadata, and a persistent human review workflow (`open -> acknowledged -> resolved | accepted | ignored`).
- **Strict source separation**: OSM-derived analytical vectors stay separate from non-authoritative manual seeds and external WMS visual references (KIUT/GESUT, Geoportal orthophoto), which are never vectorized or exported.
- **Offline-first dev-preview**: React + MapLibre GL JS inspection surface streaming derived MVT tiles from local PMTiles archives via HTTP byte ranges, plus QGIS-compatible GeoJSON artifacts.

## Architecture & Tech Stack

```text
GIS Consumer / Web Client
       │
       ▼
Node.js Express Provider (REST API + PMTiles range reads + Static SPA)
       │
       ▼
Python Geospatial Worker (OSMnx / GeoPandas / Shapely / PMTiles CLI)
```

- **Provider API**: Node.js 22, Express, TypeScript (REST API, cache orchestration, contract validation, PMTiles streaming).
- **Geospatial worker**: Python 3.14 (`uv`), OSMnx, GeoPandas, Shapely (extraction, clipping, normalization, validation, PMTiles generation).
- **Dev-preview**: React, TypeScript, Vite, MapLibre GL JS, Zustand.

### Repository layout

- `backend/geo_pipeline/` — Python geospatial worker (`domains/`, `packs/`, `runtime/`, `sources/`, `raster/`, `layers/`).
- `backend-node/src/` — Node/Express/TypeScript API (`routes/aoi/`, `services/`, `types/`).
- `frontend/src/` — React + MapLibre dev-preview (`components/`, `hooks/`, `stores/`, `types/`).
- `scripts/` — Automation split into `ci/`, `ops/`, and `data/`.
- `docs/` — [Documentation index](./docs/README.md), architecture, operator guides, and dated delivery benchmarks.

See [Architecture & Provider Contracts](./docs/architecture/architecture.md) for the complete endpoint list, schemas, and module boundaries.

## Quick Start

### Prerequisites

- **Node.js** 22+ and **pnpm** (`11.0.9`)
- **uv** with **Python 3.14**

### Install & verify offline

```bash
(cd backend && uv sync --locked --dev)
pnpm install
pnpm run verify:provider
```

`pnpm run verify:provider` runs the full offline quality gate (Python test suite, smoke check, 6 controlled negative contract probes, Node/frontend tests, lint, and builds) without querying live Overpass or WMS services. `pnpm install` also activates `.githooks/pre-push` for fast pre-push checks (`pnpm run verify:pre-push`).

### Run locally

Start the API and frontend in separate terminals (or run `docker compose up --build`):

```bash
pnpm --dir backend-node run dev
pnpm --dir frontend run dev
```

Open `http://localhost:5173`.

### Full local Rybnik demo & benchmarks

The full Rybnik snapshot is intentionally outside Git. To run against an operator-provisioned bundle and optionally record delivery metrics:

```bash
./scripts/ops/pull_local_demo_bundle.sh \
  <deploy-user>@<vps-host>:<deploy-dir>/data/bundle/rybnik_35km
pnpm run demo:local
# In a second terminal:
pnpm --dir frontend run dev
pnpm run measure:demo
```

Follow the [3–5 minute provider demo](./docs/guides/demo.md) and [Delivery Measurement Procedure](./docs/guides/performance_baseline.md) for walkthrough commands and interpretation limits.

## Production & Runtime Acquisition Policy

The live demo at [maplab.robertlacheta.pl](https://maplab.robertlacheta.pl) runs as a single multi-stage Docker container behind a reverse proxy. Runtime acquisition is controlled by `MDQ_RUNTIME_MODE` (fail-closed; defaults to `disabled`):

- `disabled` — serves prepared snapshots only.
- `demo_fixed_aoi` — public VPS mode exposing `POST /api/aoi/demo-acquisitions/rybnik_gmina_demo` for a server-validated point/radius (up to 10 km wholly inside Poland) or one-county PRG selection across any subset of the 11 domains, building PMTiles for the result. Generic runtime endpoints, force refresh, and review mutations return `403 demo_aoi_restricted`.
- `local_bounded` — developer/operator mode allowing up to 30 km or 3 adjacent PRG counties; not for public hosts.
- `trusted` — authenticated service mode requiring `MDQ_TRUSTED_ACQUISITION_TOKEN` as a bearer token.

All acquisitions are cache-first (24-hour freshness), coalesced, checksum-validated, and source-dated. See [VPS Deployment Guide](./docs/guides/deployment.md) for reverse proxy, bundle provisioning, retention, and rollback details.

## Data Attribution

OSM-derived layers retain [© OpenStreetMap contributors](https://www.openstreetmap.org/copyright) and [ODbL 1.0](https://opendatacommons.org/licenses/odbl/1-0/) attribution in both manifests (`licenses/openstreetmap-odbl.md`) and map UI. KIUT/GESUT and Geoportal orthophoto remain external WMS visual references only. See [DATA_LICENSES.md](./DATA_LICENSES.md) for full details.

## Documentation

- [Documentation Index](./docs/README.md)
- [Architecture & Provider Contracts](./docs/architecture/architecture.md)
- [UI/UX Design Baseline](./DESIGN.md)
- [3–5 Minute Provider Demo](./docs/guides/demo.md)
- [VPS Deployment Guide](./docs/guides/deployment.md)
- [Delivery Measurement Procedure](./docs/guides/performance_baseline.md)
- [Contributing & Verification Gates](./CONTRIBUTING.md)
- [Data Licensing & Attribution](./DATA_LICENSES.md)
