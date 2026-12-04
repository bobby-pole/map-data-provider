from __future__ import annotations

from pathlib import Path

from shapely.geometry import LineString, Point

from geo_pipeline.regional_etl import RegionalOsmFeature, build_regional_bundle
from geo_pipeline.regional_trace import (
    build_trace_index,
    is_trace_index_valid,
    trace_regional_feature,
)


def _fake_tippecanoe(
    *, layer_files: dict[str, Path], output_pmtiles: Path, min_zoom: int, max_zoom: int
) -> None:
    output_pmtiles.write_bytes(b"PMTiles\x03mock-trace")


def test_build_and_trace_fragmented_power_and_gas_lines(tmp_path: Path) -> None:
    features = [
        # Power terminals
        RegionalOsmFeature(
            "way",
            1,
            {"power": "substation", "name": "GPZ Północ", "voltage": "110000", "operator": "PSE"},
            Point(18.50, 50.10),
        ),
        RegionalOsmFeature(
            "way",
            2,
            {"power": "plant", "name": "Elektrownia Południe", "voltage": "110000"},
            Point(18.56, 50.10),
        ),
        # Fragmented 110 kV line (3 segments)
        RegionalOsmFeature(
            "way",
            10,
            {"power": "line", "name": "Linia 110kV A-B", "voltage": "110000"},
            LineString([(18.50, 50.10), (18.52, 50.10)]),
        ),
        RegionalOsmFeature(
            "way",
            11,
            {"power": "line", "name": "Linia 110kV A-B", "voltage": "110000"},
            LineString([(18.52, 50.10), (18.54, 50.10)]),
        ),
        RegionalOsmFeature(
            "way",
            12,
            {"power": "line", "name": "Linia 110kV A-B", "voltage": "110000"},
            LineString([(18.54, 50.10), (18.56, 50.10)]),
        ),
        # Unrelated 220 kV crossing at 18.52, 50.10 (must NOT be joined)
        RegionalOsmFeature(
            "way",
            19,
            {"power": "line", "name": "Linia 220kV Inna", "voltage": "220000"},
            LineString([(18.52, 50.10), (18.52, 50.15)]),
        ),
        # Gas terminals + 2-segment pipeline
        RegionalOsmFeature(
            "node",
            20,
            {"man_made": "gas_station", "name": "Stacja Redukcyjna", "operator": "Gaz-System"},
            Point(19.00, 51.00),
        ),
        RegionalOsmFeature(
            "node",
            21,
            {"man_made": "gasometer", "name": "Zbiornik Gazu"},
            Point(19.04, 51.00),
        ),
        RegionalOsmFeature(
            "way",
            30,
            {"man_made": "pipeline", "substance": "gas", "name": "Gazociąg DN500"},
            LineString([(19.00, 51.00), (19.02, 51.00)]),
        ),
        RegionalOsmFeature(
            "way",
            31,
            {"man_made": "pipeline", "substance": "gas", "name": "Gazociąg DN500"},
            LineString([(19.02, 51.00), (19.04, 51.00)]),
        ),
    ]

    bundle_dir = tmp_path / "bundle"
    manifest = build_regional_bundle(
        region_id="poland",
        features=features,
        output_dir=bundle_dir,
        tippecanoe_runner=_fake_tippecanoe,
    )

    sqlite_path = tmp_path / "runtime" / "poland_trace.sqlite"
    nodes_sha = manifest["artifacts"]["nodes"]["sha256"]
    edges_sha = manifest["artifacts"]["edges"]["sha256"]

    build_trace_index(
        nodes_parquet=bundle_dir / "poland_nodes.parquet",
        edges_parquet=bundle_dir / "poland_edges.parquet",
        sqlite_path=sqlite_path,
        nodes_sha256=nodes_sha,
        edges_sha256=edges_sha,
    )
    assert is_trace_index_valid(sqlite_path, nodes_sha256=nodes_sha, edges_sha256=edges_sha)
    assert not is_trace_index_valid(sqlite_path, nodes_sha256="stale", edges_sha256=edges_sha)

    # Trace from the middle power segment -> should join all 3 segments and find both terminals
    power_trace = trace_regional_feature(sqlite_path, "osm:way:11", region_id="poland")
    assert power_trace is not None
    assert {seg["id"] for seg in power_trace["segments"]} == {
        "osm:way:10",
        "osm:way:11",
        "osm:way:12",
    }
    assert {node["name"] for node in power_trace["connected_nodes"]} == {
        "GPZ Północ",
        "Elektrownia Południe",
    }

    # Trace from gas pipeline -> should join both segments and find both gas nodes
    gas_trace = trace_regional_feature(sqlite_path, "osm:way:30", region_id="poland")
    assert gas_trace is not None
    assert {seg["id"] for seg in gas_trace["segments"]} == {"osm:way:30", "osm:way:31"}
    assert {node["name"] for node in gas_trace["connected_nodes"]} == {
        "Stacja Redukcyjna",
        "Zbiornik Gazu",
    }

    # Unknown feature returns None
    assert trace_regional_feature(sqlite_path, "osm:way:999999", region_id="poland") is None
