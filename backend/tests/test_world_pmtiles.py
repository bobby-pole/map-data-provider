from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import pytest
from shapely.geometry import LineString, Point

from geo_pipeline.regional_pbf import RegionalOsmFeature, parse_voltage_volts
from geo_pipeline.world_pmtiles import (
    build_world_pmtiles,
    build_world_pmtiles_from_sources,
    classify_world_tags,
    parse_capacity_mw,
)
from geo_pipeline.world_sources import iter_world_sources_from_dir


def test_parse_voltage_volts() -> None:
    assert parse_voltage_volts("110000") == 110000
    assert parse_voltage_volts("220000;110000") == 220000
    assert parse_voltage_volts("400 kV") == 400000
    assert parse_voltage_volts("20kV") == 20000
    assert parse_voltage_volts("unknown") is None
    assert parse_voltage_volts(None) is None


def test_classify_world_tags_filters_major_infrastructure_only() -> None:
    assert classify_world_tags({"power": "plant", "name": "Bełchatów"}) == ("power", "plant")
    assert classify_world_tags({"power": "line", "voltage": "220000"}) == ("power", "line")
    assert classify_world_tags({"power": "line", "voltage": "15000"}) is None
    assert classify_world_tags({"power": "tower"}) is None

    assert classify_world_tags({"seamark:type": "cable_submarine"}) == (
        "telecom",
        "cable_submarine",
    )
    assert classify_world_tags({"submarine": "yes", "telecom": "cable"}) == ("telecom", "cable")

    assert classify_world_tags({"aeroway": "aerodrome", "iata": "WAW"}) == ("transport", "airport")
    assert classify_world_tags({"aeroway": "aerodrome", "aerodrome:type": "private"}) is None
    assert classify_world_tags({"harbour": "yes", "name": "Port Gdańsk"}) == ("transport", "port")

    assert classify_world_tags({"waterway": "dam", "name": "Zapora Solina"}) == ("water", "dam")
    assert classify_world_tags({"man_made": "water_works"}) == ("water", "water_works")
    assert classify_world_tags({"building": "residential"}) is None


def _sample_world_features() -> list[RegionalOsmFeature]:
    return [
        RegionalOsmFeature(
            "way",
            1,
            {"power": "line", "voltage": "400000", "operator": "PSE"},
            LineString([(19.0, 52.0), (20.0, 52.2)]),
        ),
        RegionalOsmFeature(
            "way",
            2,
            {"power": "line", "voltage": "15000"},
            LineString([(19.0, 52.0), (19.1, 52.0)]),
        ),
        RegionalOsmFeature(
            "way",
            3,
            {"seamark:type": "cable_submarine", "name": "Baltic Cable"},
            LineString([(18.5, 54.5), (18.6, 55.2)]),
        ),
        RegionalOsmFeature(
            "node",
            4,
            {"aeroway": "aerodrome", "iata": "WAW", "name": "Warsaw Chopin"},
            Point(20.967, 52.165),
        ),
        RegionalOsmFeature(
            "node",
            5,
            {"man_made": "water_works", "name": "Filtr Stacja"},
            Point(21.0, 52.22),
        ),
    ]


def test_build_world_pmtiles_layers_zooms_and_properties(tmp_path: Path) -> None:
    captured_layers: dict[str, list[dict]] = {}

    def fake_tippecanoe(
        *, layer_files: dict[str, Path], output_pmtiles: Path, min_zoom: int, max_zoom: int
    ) -> None:
        assert min_zoom == 0
        assert max_zoom == 12
        for layer_name, path in layer_files.items():
            captured_layers[layer_name] = [
                json.loads(line) for line in path.read_text("utf-8").splitlines() if line
            ]
        output_pmtiles.write_bytes(b"PMTiles\x03mock-world-archive")

    out_path = tmp_path / "world_infra.pmtiles"
    summary = build_world_pmtiles(
        features=_sample_world_features(),
        output_pmtiles=out_path,
        tippecanoe_runner=fake_tippecanoe,
    )

    assert set(captured_layers) == {"power", "telecom", "transport", "water"}
    assert len(captured_layers["power"]) == 1
    assert captured_layers["power"][0]["properties"]["osm_id"] == "1"
    assert summary["min_zoom"] == 0
    assert summary["max_zoom"] == 12
    assert summary["layers"] == {"power": 1, "telecom": 1, "transport": 1, "water": 1}


@pytest.mark.skipif(shutil.which("tippecanoe") is None, reason="tippecanoe not installed")
def test_build_world_pmtiles_real_tippecanoe(tmp_path: Path) -> None:
    out_path = tmp_path / "world_infra.pmtiles"
    summary = build_world_pmtiles(
        features=_sample_world_features(),
        output_pmtiles=out_path,
    )
    assert out_path.exists()
    assert out_path.read_bytes()[:7] == b"PMTiles"
    assert summary["size_bytes"] == out_path.stat().st_size


def test_classify_bess_and_data_centers_and_capacity() -> None:
    assert classify_world_tags({"power": "storage", "name": "Zarnowiec BESS"}) == (
        "power",
        "bess",
    )
    assert classify_world_tags({"power": "plant", "plant:source": "battery"}) == (
        "power",
        "bess",
    )
    assert classify_world_tags({"building": "data_center", "name": "Equinix WA1"}) == (
        "telecom",
        "data_center",
    )
    assert classify_world_tags({"industrial": "data_center"}) == ("telecom", "data_center")

    assert parse_capacity_mw("500 MW") == 500.0
    assert parse_capacity_mw("1.5 GW") == 1500.0
    assert parse_capacity_mw("2500 kW") == 2.5
    assert parse_capacity_mw("invalid") is None


def test_build_world_pmtiles_hybrid_sources_sqlite_fts_and_manifest(tmp_path: Path) -> None:
    sources_dir = tmp_path / "sources"
    sources_dir.mkdir()

    (sources_dir / "telegeography_cables.geojson").write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {"id": "c-1", "name": "MAREA", "owners": "Meta, Microsoft"},
                        "geometry": {
                            "type": "LineString",
                            "coordinates": [[-75.9, 36.8], [-3.0, 43.3]],
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (sources_dir / "ourairports.csv").write_text(
        "id,ident,type,name,latitude_deg,longitude_deg,iso_country,municipality,iata_code,gps_code,keywords\n"
        "1,EPWA,large_airport,Warsaw Chopin Airport,52.1657,20.9671,PL,Warsaw,WAW,EPWA,Okecie\n"
        "2,EPXX,small_airport,Tiny Field,52.0,20.0,PL,Nowhere,,,\n",
        encoding="utf-8",
    )
    (sources_dir / "world_port_index.csv").write_text(
        "World Port Index Number,Main Port Name,Country Code,Latitude,Longitude,Harbor Size\n"
        "28510,Gdansk,PL,54.366667,18.666667,L\n",
        encoding="utf-8",
    )
    (sources_dir / "global_power_plant_database.csv").write_text(
        "country,country_long,name,gppd_idnr,capacity_mw,latitude,longitude,primary_fuel,owner\n"
        "POL,Poland,Belchatow Power Station,WRI0001,5102.0,51.266,19.333,Coal,PGE\n",
        encoding="utf-8",
    )

    records = list(iter_world_sources_from_dir(sources_dir))
    assert len(records) == 4

    def fake_tippecanoe(
        *, layer_files: dict[str, Path], output_pmtiles: Path, min_zoom: int, max_zoom: int
    ) -> None:
        output_pmtiles.write_bytes(b"PMTiles\x03mock-hybrid")

    out_pmtiles = tmp_path / "world_infra.pmtiles"
    out_sqlite = tmp_path / "world_search.sqlite"
    out_manifest = tmp_path / "world_manifest.json"

    summary = build_world_pmtiles_from_sources(
        sources_dir=sources_dir,
        output_pmtiles=out_pmtiles,
        output_sqlite=out_sqlite,
        output_manifest=out_manifest,
        tippecanoe_runner=fake_tippecanoe,
    )

    assert summary["layers"] == {"power": 1, "telecom": 1, "transport": 2}
    assert summary["search_rows"] == 4
    assert out_manifest.exists()
    manifest_data = json.loads(out_manifest.read_text("utf-8"))
    assert manifest_data["search_rows"] == 4

    conn = sqlite3.connect(f"file:{out_sqlite}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            """
            SELECT a.id, a.name, a.node_type, a.capacity_mw
            FROM world_assets_fts f
            JOIN world_assets a ON a.rowid = f.rowid
            WHERE world_assets_fts MATCH 'Belchatow*'
            """
        ).fetchall()
        assert len(rows) == 1
        assert rows[0][0] == "wri:plant:WRI0001"
        assert rows[0][3] == 5102.0

        waw_rows = conn.execute(
            """
            SELECT a.id, a.name
            FROM world_assets_fts f
            JOIN world_assets a ON a.rowid = f.rowid
            WHERE world_assets_fts MATCH 'WAW*'
            """
        ).fetchall()
        assert len(waw_rows) == 1
        assert waw_rows[0][0] == "oa:airport:EPWA"
    finally:
        conn.close()
