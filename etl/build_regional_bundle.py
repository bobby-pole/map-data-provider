#!/usr/bin/env python3
"""CLI entrypoint for offline regional batch ETL (`.osm.pbf` -> PMTiles + Parquet)."""

from __future__ import annotations

import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from geo_pipeline.regional_etl import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
