from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from shapely.geometry import LineString, Point

from geo_pipeline.regional_pbf import RegionalOsmFeature, parse_voltage_volts
from geo_pipeline.world_pmtiles import build_world_pmtiles, classify_world_tags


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
