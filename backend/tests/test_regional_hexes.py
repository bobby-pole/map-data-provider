from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq
import rasterio
from rasterio.transform import from_origin
from shapely.geometry import LineString, Point, Polygon

from geo_pipeline.regional_etl import RegionalOsmFeature, build_regional_bundle
from geo_pipeline.regional_hexes import PrgAreaRecord


def _write_mock_worldpop_tif(path: Path) -> None:
    # Covers lon 18.40..18.70, lat 50.00..50.20 with 0.01 deg pixels (30x20), ~50 people/pixel
    transform = from_origin(18.40, 50.20, 0.01, 0.01)
    data = np.full((20, 30), 50.0, dtype=np.float32)
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=20,
        width=30,
        count=1,
        dtype="float32",
        crs="EPSG:4326",
        transform=transform,
        nodata=-9999.0,
    ) as dst:
        dst.write(data, 1)


def test_build_regional_bundle_generates_h3_prg_buildings_and_worldpop(tmp_path: Path) -> None:
    worldpop_tif = tmp_path / "pol_worldpop_mock.tif"
    _write_mock_worldpop_tif(worldpop_tif)

    powiat_poly = Polygon([(18.45, 50.05), (18.65, 50.05), (18.65, 50.15), (18.45, 50.15)])
    gmina_poly = Polygon([(18.48, 50.07), (18.62, 50.07), (18.62, 50.13), (18.48, 50.13)])
    prg_records = [
        PrgAreaRecord("2473", "powiat", "Powiat Rybnik", powiat_poly),
        PrgAreaRecord("2473011", "gmina", "Rybnik", gmina_poly),
    ]

    features = [
        RegionalOsmFeature(
            "node",
            1,
            {"power": "substation", "voltage": "110000", "name": "GPZ Rybnik"},
            Point(18.50, 50.10),
        ),
        # Residential buildings (excluded from nodes.parquet, counted into H3 hexes!)
        RegionalOsmFeature(
            "way",
            2,
            {"building": "residential"},
            Polygon([(18.501, 50.100), (18.502, 50.100), (18.502, 50.101), (18.501, 50.101)]),
        ),
        RegionalOsmFeature(
            "way",
            3,
            {"building": "apartments"},
            Polygon([(18.503, 50.100), (18.504, 50.100), (18.504, 50.101), (18.503, 50.101)]),
        ),
        # Long power line crossing multiple H3 res-7 hexes
        RegionalOsmFeature(
            "way",
            4,
            {"power": "line", "voltage": "110000"},
            LineString([(18.50, 50.10), (18.58, 50.10)]),
        ),
    ]

    def fake_tippecanoe(**kwargs: object) -> None:
        Path(str(kwargs["output_pmtiles"])).write_bytes(b"PMTiles\x03mock")

    manifest = build_regional_bundle(
        region_id="poland",
        features=features,
        output_dir=tmp_path,
        tippecanoe_runner=fake_tippecanoe,
        generated_at="2026-12-17T00:00:00Z",
        prg_records=prg_records,
        worldpop_raster=worldpop_tif,
    )

    # Nodes parquet only has the substation (not residential buildings)
    assert manifest["artifacts"]["nodes"]["row_count"] == 1
    assert "hexes" in manifest["artifacts"]
    assert "hex_edges" in manifest["artifacts"]
    assert "prg" in manifest["artifacts"]

    hexes_rows = pq.read_table(tmp_path / "poland_hexes.parquet").to_pylist()
    hex_edges_rows = pq.read_table(tmp_path / "poland_hex_edges.parquet").to_pylist()
    prg_rows = pq.read_table(tmp_path / "poland_prg.parquet").to_pylist()

    assert len(hexes_rows) >= 2
    assert sum(r["building_count"] for r in hexes_rows) == 2
    assert sum(r["population_est"] for r in hexes_rows) > 0.0
    assert any(r["teryt_powiat"] == "2473" and r["teryt_gmina"] == "2473011" for r in hexes_rows)

    assert len(hex_edges_rows) >= 1
    assert all(
        r["domain"] == "power" and r["evidence"] == "inferred_from_lines" for r in hex_edges_rows
    )

    powiat_row = next(r for r in prg_rows if r["teryt_code"] == "2473")
    assert powiat_row["building_count"] == 2
    assert powiat_row["population_est"] > 0.0
    assert json.loads((tmp_path / "manifest.json").read_text("utf-8"))["artifacts"]["hexes"][
        "row_count"
    ] == len(hexes_rows)
