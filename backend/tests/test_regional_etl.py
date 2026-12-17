from __future__ import annotations

import hashlib
import io
import json
import shutil
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from shapely.geometry import LineString, Point, Polygon

from geo_pipeline.regional_etl import (
    EDGES_SCHEMA,
    NODES_SCHEMA,
    RegionalOsmFeature,
    build_regional_bundle,
    is_relevant_regional_tags,
)
from geo_pipeline.regional_pbf import REGION_PRESETS, resolve_pbf_input


def _sample_regional_features() -> list[RegionalOsmFeature]:
    substation_poly = Polygon([(18.54, 50.09), (18.55, 50.09), (18.55, 50.10), (18.54, 50.10)])
    hospital_poly = Polygon([(18.56, 50.10), (18.57, 50.10), (18.57, 50.11), (18.56, 50.11)])
    return [
        RegionalOsmFeature(
            "way",
            101,
            {"power": "line", "voltage": "110000", "operator": "Tauron"},
            LineString([(18.545, 50.095), (18.565, 50.095)]),
        ),
        RegionalOsmFeature(
            "way",
            102,
            {"power": "substation", "name": "GPZ Rybnik", "voltage": "110000"},
            substation_poly,
        ),
        RegionalOsmFeature(
            "node",
            103,
            {"power": "tower"},
            Point(18.55, 50.095),
        ),
        RegionalOsmFeature(
            "way",
            104,
            {"amenity": "hospital", "name": "Szpital Wojewódzki"},
            hospital_poly,
        ),
        RegionalOsmFeature(
            "node",
            105,
            {"man_made": "water_works", "name": "SUW Śląsk"},
            Point(18.58, 50.11),
        ),
        RegionalOsmFeature(
            "way",
            106,
            {"man_made": "pipeline", "substance": "water"},
            LineString([(18.58, 50.11), (18.59, 50.11)]),
        ),
        RegionalOsmFeature(
            "way",
            107,
            {"man_made": "pipeline", "substance": "gas"},
            LineString([(18.59, 50.11), (18.60, 50.11)]),
        ),
        RegionalOsmFeature(
            "node",
            108,
            {"man_made": "heat_exchanger", "name": "Węzeł Cieplny"},
            Point(18.61, 50.12),
        ),
        RegionalOsmFeature(
            "node",
            109,
            {"man_made": "wastewater_plant", "name": "Oczyszczalnia"},
            Point(18.62, 50.12),
        ),
        RegionalOsmFeature(
            "node",
            110,
            {"man_made": "mast", "tower:type": "communication"},
            Point(18.63, 50.12),
        ),
        RegionalOsmFeature(
            "node",
            111,
            {"amenity": "townhall", "name": "Urząd Miasta"},
            Point(18.64, 50.12),
        ),
        RegionalOsmFeature(
            "node",
            112,
            {"railway": "station", "name": "Rybnik"},
            Point(18.54, 50.10),
        ),
        RegionalOsmFeature(
            "way",
            113,
            {"man_made": "bridge", "name": "Most na Rudzie"},
            LineString([(18.53, 50.10), (18.535, 50.10)]),
        ),
        RegionalOsmFeature(
            "node",
            114,
            {"landuse": "industrial", "name": "Strefa Przemysłowa"},
            Point(18.65, 50.13),
        ),
        # Presentation-only background layers
        RegionalOsmFeature(
            "way",
            201,
            {"highway": "primary", "name": "DW935"},
            LineString([(18.52, 50.09), (18.53, 50.09)]),
        ),
        RegionalOsmFeature(
            "way",
            202,
            {"railway": "rail"},
            LineString([(18.52, 50.08), (18.53, 50.08)]),
        ),
        RegionalOsmFeature(
            "way",
            203,
            {"waterway": "river", "name": "Ruda"},
            LineString([(18.51, 50.08), (18.52, 50.08)]),
        ),
    ]


def test_build_regional_bundle_generates_manifest_parquet_and_pmtiles_inputs(
    tmp_path: Path,
) -> None:
    captured_layers: dict[str, list[dict]] = {}

    def fake_tippecanoe(
        *, layer_files: dict[str, Path], output_pmtiles: Path, min_zoom: int, max_zoom: int
    ) -> None:
        assert min_zoom == 5
        assert max_zoom == 14
        for layer_name, path in layer_files.items():
            captured_layers[layer_name] = [
                json.loads(line) for line in path.read_text("utf-8").splitlines() if line
            ]
        output_pmtiles.write_bytes(b"PMTiles\x03mock-regional-archive")

    manifest = build_regional_bundle(
        region_id="slaskie",
        features=_sample_regional_features(),
        output_dir=tmp_path,
        tippecanoe_runner=fake_tippecanoe,
        generated_at="2026-11-30T12:00:00Z",
    )

    assert manifest["schema_version"] == "regional_manifest/v1"
    assert manifest["pmtiles_schema"] == "regional_v1"
    assert manifest["region_id"] == "slaskie"
    assert manifest["source_registry_id"] == "openstreetmap"
    assert manifest["source"] == "openstreetmap"
    assert manifest["source_confidence"] == "medium"
    assert manifest["attribution"] == "© OpenStreetMap contributors"
    assert manifest["license"] == "ODbL-1.0"

    # Verify per-artifact sha256 and size_bytes
    for key in ("pmtiles", "nodes", "edges"):
        entry = manifest["artifacts"][key]
        artifact_path = tmp_path / entry["path"]
        assert artifact_path.exists()
        assert entry["size_bytes"] == artifact_path.stat().st_size
        assert entry["sha256"] == hashlib.sha256(artifact_path.read_bytes()).hexdigest()

    # Power supports must be excluded from both PMTiles and Parquet
    assert "power_assets" in captured_layers
    power_asset_ids = {item["properties"]["id"] for item in captured_layers["power_assets"]}
    assert "osm:way:102" in power_asset_ids
    assert "osm:node:103" not in power_asset_ids

    # Polygons remain polygons in PMTiles but become representative_point in nodes.parquet
    substation_pmtiles = next(
        item for item in captured_layers["power_assets"] if item["id"] == "osm:way:102"
    )
    assert substation_pmtiles["geometry"]["type"] == "Polygon"

    # Presentation-only layers are in PMTiles with presentation_only=True, but NOT in Parquet
    layer_meta = {entry["source_layer"]: entry for entry in manifest["pmtiles_layers"]}
    for bg_layer in ("transport_roads", "transport_railways", "water_waterways"):
        assert bg_layer in layer_meta
        assert layer_meta[bg_layer]["presentation_only"] is True

    nodes_table = pq.read_table(tmp_path / "slaskie_nodes.parquet")
    edges_table = pq.read_table(tmp_path / "slaskie_edges.parquet")
    assert nodes_table.schema.names == NODES_SCHEMA.names
    assert edges_table.schema.names == EDGES_SCHEMA.names

    nodes_by_id = {row["id"]: row for row in nodes_table.to_pylist()}
    assert "osm:way:102" in nodes_by_id
    assert "osm:way:104" in nodes_by_id
    assert nodes_by_id["osm:way:102"]["source"] == "openstreetmap"
    assert nodes_by_id["osm:way:102"]["license"] == "ODbL-1.0"
    assert 18.54 <= nodes_by_id["osm:way:102"]["lon"] <= 18.55
    assert "osm:way:201" not in nodes_by_id

    edges = edges_table.to_pylist()
    edge_domains = {row["domain"] for row in edges}
    assert {"power", "water", "gas"} <= edge_domains
    assert "osm:way:201" not in {row["src_id"].split(":start")[0] for row in edges}


def test_build_poland_bundle_batched_parquet_and_manifest_contract(tmp_path: Path) -> None:
    captured_layers: dict[str, list[dict]] = {}

    def fake_tippecanoe(
        *, layer_files: dict[str, Path], output_pmtiles: Path, min_zoom: int, max_zoom: int
    ) -> None:
        assert min_zoom == 5
        assert max_zoom == 14
        for layer_name, path in layer_files.items():
            captured_layers[layer_name] = [
                json.loads(line) for line in path.read_text("utf-8").splitlines() if line
            ]
        output_pmtiles.write_bytes(b"PMTiles\x03mock-poland-archive")

    manifest = build_regional_bundle(
        region_id="poland",
        features=_sample_regional_features(),
        output_dir=tmp_path,
        tippecanoe_runner=fake_tippecanoe,
        generated_at="2026-12-04T12:00:00Z",
        batch_size=2,
    )

    assert manifest["schema_version"] == "regional_manifest/v1"
    assert manifest["region_id"] == "poland"
    assert manifest["pmtiles_schema"] == "regional_v1"
    assert manifest["bbox"] == [14.12, 49.0, 24.15, 54.84]
    assert manifest["source"] == "openstreetmap"
    assert manifest["source_confidence"] == "medium"
    assert manifest["attribution"] == "© OpenStreetMap contributors"
    assert manifest["license"] == "ODbL-1.0"
    assert (
        manifest["artifacts"]["nodes"]["url"]
        == "/api/regions/poland/artifacts/poland_nodes.parquet"
    )
    assert (
        manifest["artifacts"]["edges"]["url"]
        == "/api/regions/poland/artifacts/poland_edges.parquet"
    )

    for key in ("pmtiles", "nodes", "edges"):
        entry = manifest["artifacts"][key]
        artifact_path = tmp_path / entry["path"]
        assert artifact_path.exists()
        assert entry["size_bytes"] == artifact_path.stat().st_size
        assert entry["sha256"] == hashlib.sha256(artifact_path.read_bytes()).hexdigest()

    # Verify PMTiles GeoJSON properties include osm_id
    sample_line = captured_layers["power_lines"][0]
    assert set(sample_line["properties"]) >= {
        "id",
        "domain",
        "node_type",
        "name",
        "voltage",
        "operator",
        "osm_id",
        "source",
        "source_confidence",
    }

    nodes_table = pq.read_table(tmp_path / "poland_nodes.parquet")
    edges_table = pq.read_table(tmp_path / "poland_edges.parquet")
    assert nodes_table.schema.names == NODES_SCHEMA.names
    assert edges_table.schema.names == EDGES_SCHEMA.names
    assert nodes_table.schema.field("lon").type == pa.float64()
    assert nodes_table.schema.field("lat").type == pa.float64()
    assert nodes_table.schema.field("critical").type == pa.bool_()
    assert edges_table.schema.field("weight").type == pa.float64()
    assert edges_table.schema.field("geom_wkt").type == pa.string()


@pytest.mark.skipif(shutil.which("tippecanoe") is None, reason="tippecanoe not installed")
def test_build_poland_bundle_real_tippecanoe(tmp_path: Path) -> None:
    manifest = build_regional_bundle(
        region_id="poland",
        features=_sample_regional_features(),
        output_dir=tmp_path,
        generated_at="2026-12-04T12:00:00Z",
    )
    pmtiles_path = tmp_path / "poland_infra.pmtiles"
    assert pmtiles_path.exists()
    assert pmtiles_path.read_bytes()[:7] == b"PMTiles"
    assert manifest["artifacts"]["pmtiles"]["size_bytes"] == pmtiles_path.stat().st_size


def test_poland_tag_prefilter_and_pbf_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert is_relevant_regional_tags({"power": "line", "voltage": "110000"}) is True
    assert is_relevant_regional_tags({"power": "tower"}) is False
    assert is_relevant_regional_tags({"building": "yes"}) is False

    class _FakeResponse(io.BytesIO):
        def __enter__(self) -> _FakeResponse:
            return self

        def __exit__(self, *args: object) -> None:
            self.close()

    requested_urls: list[str] = []

    def fake_urlopen(url: str, timeout: float = 120.0) -> _FakeResponse:
        requested_urls.append(url)
        return _FakeResponse(b"PBF_MOCK_BYTES")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    downloaded = resolve_pbf_input(
        region_id="poland",
        pbf=None,
        download=True,
        output_dir=tmp_path,
    )
    assert requested_urls == [REGION_PRESETS["poland"].pbf_url]
    assert downloaded == tmp_path / "poland-latest.osm.pbf"
    assert downloaded.read_bytes() == b"PBF_MOCK_BYTES"


def test_spatial_line_snapping_and_backup_power_topology(tmp_path: Path) -> None:
    # Polygon substations whose representative_point() is inside, while lines stop at fence / nearby (~40m)
    gpz_a = Polygon([(18.500, 50.100), (18.502, 50.100), (18.502, 50.102), (18.500, 50.102)])
    gpz_b = Polygon([(18.540, 50.100), (18.542, 50.100), (18.542, 50.102), (18.540, 50.102)])
    mv_sub = Polygon([(18.520, 50.100), (18.521, 50.100), (18.521, 50.101), (18.520, 50.101)])

    features = [
        RegionalOsmFeature(
            "way", 1, {"power": "substation", "voltage": "110000", "name": "GPZ A"}, gpz_a
        ),
        RegionalOsmFeature(
            "way", 2, {"power": "substation", "voltage": "110000", "name": "GPZ B"}, gpz_b
        ),
        RegionalOsmFeature(
            "way", 3, {"power": "substation", "voltage": "20000", "name": "ST MV"}, mv_sub
        ),
        # Line from GPZ A fence -> intermediate junction -> MV sub boundary
        RegionalOsmFeature(
            "way",
            10,
            {"power": "line", "voltage": "110000"},
            LineString([(18.5021, 50.101), (18.511, 50.101)]),
        ),
        RegionalOsmFeature(
            "way",
            11,
            {"power": "line", "voltage": "20000"},
            LineString([(18.51105, 50.10105), (18.5199, 50.1005)]),
        ),
        # Second line connecting MV sub boundary -> GPZ B fence (provides backup_power!)
        RegionalOsmFeature(
            "way",
            12,
            {"power": "line", "voltage": "20000"},
            LineString([(18.5211, 50.1005), (18.5399, 50.101)]),
        ),
    ]

    def fake_tippecanoe(**kwargs: object) -> None:
        Path(str(kwargs["output_pmtiles"])).write_bytes(b"PMTiles\x03mock")

    build_regional_bundle(
        region_id="poland",
        features=features,
        output_dir=tmp_path,
        tippecanoe_runner=fake_tippecanoe,
        generated_at="2026-12-16T12:00:00Z",
    )

    edges_table = pq.read_table(tmp_path / "poland_edges.parquet")
    rows = edges_table.to_pylist()
    relations = {(r["src_id"], r["dst_id"], r["relation"]) for r in rows}

    # Physical segments snapped to GPZ A, GPZ B, and ST MV (instead of failing on round(lon, 6))
    assert any(r[0] == "osm:way:1" and r[2] == "line" for r in relations)
    assert any(r[1] == "osm:way:2" and r[2] == "line" for r in relations)

    # Derived feeds_mv + backup_power to MV substation (osm:way:3) from the two distinct GPZs
    feeds_to_mv = [r for r in relations if r[1] == "osm:way:3" and r[2] == "feeds_mv"]
    backups_to_mv = [r for r in relations if r[1] == "osm:way:3" and r[2] == "backup_power"]
    assert len(feeds_to_mv) == 1
    assert len(backups_to_mv) == 1
    assert {feeds_to_mv[0][0], backups_to_mv[0][0]} == {"osm:way:1", "osm:way:2"}
