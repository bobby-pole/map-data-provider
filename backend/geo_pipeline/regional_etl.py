"""Offline regional batch ETL for generating PMTiles (regional_v1) and Parquet graph tables."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
from shapely import wkb, wkt
from shapely.geometry import mapping
from shapely.geometry.base import BaseGeometry

from geo_pipeline.domains.bridges import category_for_osm_feature as bridges_category
from geo_pipeline.domains.district_heating import (
    category_for_osm_feature as district_heating_category,
)
from geo_pipeline.domains.emergency import category_for_osm_feature as emergency_category
from geo_pipeline.domains.gas import category_for_osm_feature as gas_category
from geo_pipeline.domains.industrial import category_for_osm_feature as industrial_category
from geo_pipeline.domains.public_services import category_for_osm_feature as public_category
from geo_pipeline.domains.sewer import category_for_osm_feature as sewer_category
from geo_pipeline.domains.telecom import category_for_osm_feature as telecom_category
from geo_pipeline.domains.transport import category_for_osm_feature as transport_category
from geo_pipeline.domains.water import category_for_osm_feature as water_category
from geo_pipeline.source_registry import load_source_registry

REGIONAL_MANIFEST_SCHEMA_VERSION = "regional_manifest/v1"
PMTILES_SCHEMA_VERSION = "regional_v1"

OSM_SOURCE_REGISTRY_ID = "openstreetmap"
OSM_SOURCE_NAME = "openstreetmap"
OSM_SOURCE_CONFIDENCE = "medium"
OSM_ATTRIBUTION = "© OpenStreetMap contributors"
OSM_LICENSE = "ODbL-1.0"

CORE_REGIONAL_DOMAINS: tuple[str, ...] = (
    "power",
    "emergency",
    "water",
    "transport",
    "bridges",
    "public",
    "telecom",
    "district_heating",
    "industrial",
    "gas",
    "sewer",
)

PHYSICAL_EDGE_DOMAINS = frozenset(
    {"power", "water", "gas", "district_heating", "sewer", "transport"}
)

CRITICAL_DOMAINS = frozenset({"power", "emergency", "water", "gas", "district_heating", "telecom"})

POWER_LINE_VALUES = frozenset({"line", "minor_line", "cable"})
POWER_ASSET_VALUES = frozenset({"substation", "plant", "generator", "transformer", "switch"})
POWER_SUPPORT_VALUES = frozenset({"tower", "pole", "portal", "utility_pole"})

REGIONAL_LAYER_SPECS: dict[str, tuple[str, bool, int, int]] = {
    "power_lines": ("power", False, 5, 14),
    "power_assets": ("power", False, 7, 14),
    "water_facilities": ("water", False, 8, 14),
    "water_pipelines": ("water", False, 7, 14),
    "gas_pipelines": ("gas", False, 7, 14),
    "district_heating_plants": ("district_heating", False, 8, 14),
    "sewer_facilities": ("sewer", False, 9, 14),
    "telecom_towers": ("telecom", False, 9, 14),
    "emergency_facilities": ("emergency", False, 8, 14),
    "public_administration": ("public", False, 9, 14),
    "transport_nodes": ("transport", False, 8, 14),
    "bridges_structures": ("bridges", False, 9, 14),
    "industrial_sites": ("industrial", False, 8, 14),
    "transport_roads": ("transport", True, 6, 14),
    "transport_railways": ("transport", True, 6, 14),
    "water_waterways": ("water", True, 7, 14),
}

_DOMAIN_CLASSIFIERS: tuple[tuple[str, Callable[[dict[str, Any]], str | None]], ...] = (
    ("emergency", emergency_category),
    ("public", public_category),
    ("bridges", bridges_category),
    ("water", water_category),
    ("gas", gas_category),
    ("sewer", sewer_category),
    ("industrial", industrial_category),
    ("telecom", telecom_category),
    ("district_heating", district_heating_category),
    ("transport", transport_category),
)

NODES_SCHEMA = pa.schema(
    [
        pa.field("id", pa.string()),
        pa.field("domain", pa.string()),
        pa.field("node_type", pa.string()),
        pa.field("name", pa.string()),
        pa.field("lon", pa.float64()),
        pa.field("lat", pa.float64()),
        pa.field("critical", pa.bool_()),
        pa.field("voltage", pa.string()),
        pa.field("operator", pa.string()),
        pa.field("osm_id", pa.string()),
        pa.field("source", pa.string()),
        pa.field("source_confidence", pa.string()),
        pa.field("attribution", pa.string()),
        pa.field("license", pa.string()),
        pa.field("props", pa.string()),
    ]
)

EDGES_SCHEMA = pa.schema(
    [
        pa.field("src_id", pa.string()),
        pa.field("dst_id", pa.string()),
        pa.field("relation", pa.string()),
        pa.field("domain", pa.string()),
        pa.field("weight", pa.float64()),
        pa.field("geom_wkb", pa.binary()),
        pa.field("geom_wkt", pa.string()),
        pa.field("source", pa.string()),
        pa.field("source_confidence", pa.string()),
        pa.field("props", pa.string()),
    ]
)


@dataclass(frozen=True)
class RegionalOsmFeature:
    """Normalized OSM element ready for regional classification."""

    osm_type: str
    osm_id: int | str
    tags: dict[str, Any]
    geometry: BaseGeometry

    @property
    def stable_id(self) -> str:
        return f"osm:{self.osm_type}:{self.osm_id}"


def _sha256_file(file_path: Path) -> str:
    digest = hashlib.sha256()
    with file_path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _assert_osm_registry_eligible() -> None:
    registry = load_source_registry()
    sources = {entry["id"]: entry for entry in registry.get("sources", [])}
    osm_entry = sources.get(OSM_SOURCE_REGISTRY_ID)
    if not osm_entry:
        raise ValueError("Source registry does not contain 'openstreetmap'.")
    if osm_entry.get("distribution", {}).get("public_export") != "allowed":
        raise ValueError("Source 'openstreetmap' is not eligible for public export.")


def _classify_power(tags: dict[str, Any], geom_type: str) -> tuple[str, str] | None:
    power_tag = tags.get("power")
    if not isinstance(power_tag, str):
        return None
    if power_tag in POWER_SUPPORT_VALUES:
        return None
    if power_tag in POWER_LINE_VALUES and geom_type in {"LineString", "MultiLineString"}:
        return "power_lines", power_tag
    if power_tag in POWER_ASSET_VALUES:
        return "power_assets", power_tag
    return None


def _classify_feature(
    feature: RegionalOsmFeature,
) -> tuple[str, str, str, bool] | None:
    """Return `(source_layer, domain, node_type, presentation_only)` or None."""

    tags = feature.tags
    geom_type = feature.geometry.geom_type

    power_match = _classify_power(tags, geom_type)
    if power_match is not None:
        source_layer, node_type = power_match
        return source_layer, "power", node_type, False

    is_line = geom_type in {"LineString", "MultiLineString"}
    for domain, classifier in _DOMAIN_CLASSIFIERS:
        category = classifier(tags)
        if not category:
            continue
        if domain == "emergency":
            return "emergency_facilities", "emergency", category, False
        if domain == "public":
            return "public_administration", "public", category, False
        if domain == "bridges":
            return "bridges_structures", "bridges", category, False
        if domain == "water":
            if category == "waterways":
                return "water_waterways", "water", category, True
            if category == "pipelines" or is_line:
                return "water_pipelines", "water", category, False
            return "water_facilities", "water", category, False
        if domain == "gas":
            return "gas_pipelines", "gas", category, False
        if domain == "sewer":
            return "sewer_facilities", "sewer", category, False
        if domain == "industrial":
            return "industrial_sites", "industrial", category, False
        if domain == "telecom":
            return "telecom_towers", "telecom", category, False
        if domain == "district_heating":
            return "district_heating_plants", "district_heating", category, False
        if domain == "transport":
            if category == "roads":
                return "transport_roads", "transport", category, True
            if category == "railways":
                return "transport_railways", "transport", category, True
            return "transport_nodes", "transport", category, False

    return None


def _geometry_kind(geom_types: set[str]) -> str:
    if not geom_types:
        return "mixed"
    if geom_types <= {"Point", "MultiPoint"}:
        return "point"
    if geom_types <= {"LineString", "MultiLineString"}:
        return "line"
    if geom_types <= {"Polygon", "MultiPolygon"}:
        return "polygon"
    return "mixed"


def _iter_linestrings(geometry: BaseGeometry) -> list[Any]:
    if geometry.geom_type == "LineString":
        return [geometry]
    if geometry.geom_type == "MultiLineString":
        return list(geometry.geoms)
    return []


def _coord_key(lon: float, lat: float) -> tuple[float, float]:
    return (round(lon, 6), round(lat, 6))


def load_pbf_features(pbf_path: Path) -> list[RegionalOsmFeature]:
    """Read OSM features from a regional `.osm.pbf` file using pyosmium."""

    try:
        import osmium
    except ImportError as exc:
        raise RuntimeError(
            "pyosmium ('osmium') is required to parse .osm.pbf files. "
            "Install it in an offline ETL environment (e.g. `uv pip install osmium`)."
        ) from exc

    wkb_factory = osmium.geom.WKBFactory()
    collected: list[RegionalOsmFeature] = []

    class _Handler(osmium.SimpleHandler):
        def node(self, n: Any) -> None:
            if not n.tags:
                return
            tags = {tag.k: tag.v for tag in n.tags}
            geom = wkb.loads(bytes.fromhex(wkb_factory.create_point(n)))
            collected.append(RegionalOsmFeature("node", n.id, tags, geom))

        def way(self, w: Any) -> None:
            if not w.tags or len(w.nodes) < 2:
                return
            tags = {tag.k: tag.v for tag in w.tags}
            try:
                if w.is_closed() and len(w.nodes) >= 4 and tags.get("area") != "no":
                    geom = wkb.loads(bytes.fromhex(wkb_factory.create_multipolygon(w)))
                else:
                    geom = wkb.loads(bytes.fromhex(wkb_factory.create_linestring(w)))
            except Exception:
                return
            collected.append(RegionalOsmFeature("way", w.id, tags, geom))

        def area(self, a: Any) -> None:
            if a.from_way() or not a.tags:
                return
            tags = {tag.k: tag.v for tag in a.tags}
            try:
                geom = wkb.loads(bytes.fromhex(wkb_factory.create_multipolygon(a)))
            except Exception:
                return
            collected.append(RegionalOsmFeature("relation", a.orig_id(), tags, geom))

    handler = _Handler()
    handler.apply_file(str(pbf_path), locations=True, idx="flex_mem")
    return collected


def run_tippecanoe(
    *,
    layer_files: dict[str, Path],
    output_pmtiles: Path,
    min_zoom: int = 5,
    max_zoom: int = 14,
) -> None:
    """Invoke tippecanoe to build a single regional_v1 PMTiles archive."""

    tippecanoe_bin = shutil.which("tippecanoe")
    if tippecanoe_bin is None:
        raise RuntimeError(
            "tippecanoe binary is required to build regional PMTiles archives. "
            "Install tippecanoe in your offline ETL environment."
        )

    command = [
        tippecanoe_bin,
        "-o",
        str(output_pmtiles),
        "--force",
        f"--minimum-zoom={min_zoom}",
        f"--maximum-zoom={max_zoom}",
        "--drop-densest-as-needed",
        "--extend-zooms-if-still-dropping",
        "--attribution",
        OSM_ATTRIBUTION,
    ]
    for source_layer, geojsonl_path in sorted(layer_files.items()):
        command.extend(["-L", f"{source_layer}:{geojsonl_path}"])

    subprocess.run(command, check=True, capture_output=True, text=True)


def build_regional_bundle(
    *,
    region_id: str,
    features: Iterable[RegionalOsmFeature],
    output_dir: Path,
    tippecanoe_runner: Callable[..., None] | None = None,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Generate `{region}_infra.pmtiles`, `{region}_nodes.parquet`, `{region}_edges.parquet`, and `manifest.json`."""

    _assert_osm_registry_eligible()
    output_dir.mkdir(parents=True, exist_ok=True)
    timestamp = generated_at or datetime.now(UTC).isoformat().replace("+00:00", "Z")

    layer_features: dict[str, list[dict[str, Any]]] = {}
    layer_geom_types: dict[str, set[str]] = {}
    node_rows: list[dict[str, Any]] = []
    edge_candidates: list[tuple[RegionalOsmFeature, str, str, Any]] = []
    node_coord_index: dict[tuple[str, tuple[float, float]], str] = {}

    min_lon = float("inf")
    min_lat = float("inf")
    max_lon = float("-inf")
    max_lat = float("-inf")

    for feature in features:
        if feature.geometry.is_empty:
            continue
        classified = _classify_feature(feature)
        if classified is None:
            continue
        source_layer, domain, node_type, presentation_only = classified
        stable_id = feature.stable_id
        bounds = feature.geometry.bounds
        min_lon = min(min_lon, bounds[0])
        min_lat = min(min_lat, bounds[1])
        max_lon = max(max_lon, bounds[2])
        max_lat = max(max_lat, bounds[3])

        tags = feature.tags
        props_json = json.dumps(tags, ensure_ascii=False, sort_keys=True)
        geojson_feature = {
            "type": "Feature",
            "id": stable_id,
            "properties": {
                "id": stable_id,
                "domain": domain,
                "node_type": node_type,
                "name": tags.get("name"),
                "voltage": tags.get("voltage"),
                "operator": tags.get("operator"),
                "presentation_only": presentation_only,
                "source": OSM_SOURCE_NAME,
                "source_confidence": OSM_SOURCE_CONFIDENCE,
            },
            "geometry": mapping(feature.geometry),
        }
        layer_features.setdefault(source_layer, []).append(geojson_feature)
        layer_geom_types.setdefault(source_layer, set()).add(feature.geometry.geom_type)

        if presentation_only:
            continue

        is_line = feature.geometry.geom_type in {"LineString", "MultiLineString"}
        if is_line and domain in PHYSICAL_EDGE_DOMAINS:
            for line in _iter_linestrings(feature.geometry):
                edge_candidates.append((feature, domain, node_type, line))
            continue

        rep_point = (
            feature.geometry
            if feature.geometry.geom_type == "Point"
            else feature.geometry.representative_point()
        )
        lon = float(rep_point.x)
        lat = float(rep_point.y)
        node_coord_index[(domain, _coord_key(lon, lat))] = stable_id
        node_rows.append(
            {
                "id": stable_id,
                "domain": domain,
                "node_type": node_type,
                "name": str(tags["name"]) if tags.get("name") is not None else None,
                "lon": lon,
                "lat": lat,
                "critical": bool(domain in CRITICAL_DOMAINS),
                "voltage": str(tags["voltage"]) if tags.get("voltage") is not None else None,
                "operator": str(tags["operator"]) if tags.get("operator") is not None else None,
                "osm_id": str(feature.osm_id),
                "source": OSM_SOURCE_NAME,
                "source_confidence": OSM_SOURCE_CONFIDENCE,
                "attribution": OSM_ATTRIBUTION,
                "license": OSM_LICENSE,
                "props": props_json,
            }
        )

    edge_rows: list[dict[str, Any]] = []
    for feature, domain, node_type, line in edge_candidates:
        coords = list(line.coords)
        if len(coords) < 2:
            continue
        start_key = _coord_key(float(coords[0][0]), float(coords[0][1]))
        end_key = _coord_key(float(coords[-1][0]), float(coords[-1][1]))
        src_id = node_coord_index.get((domain, start_key), f"{feature.stable_id}:start")
        dst_id = node_coord_index.get((domain, end_key), f"{feature.stable_id}:end")
        edge_rows.append(
            {
                "src_id": src_id,
                "dst_id": dst_id,
                "relation": node_type,
                "domain": domain,
                "weight": float(line.length),
                "geom_wkb": wkb.dumps(line),
                "geom_wkt": wkt.dumps(line),
                "source": OSM_SOURCE_NAME,
                "source_confidence": OSM_SOURCE_CONFIDENCE,
                "props": json.dumps(feature.tags, ensure_ascii=False, sort_keys=True),
            }
        )

    nodes_path = output_dir / f"{region_id}_nodes.parquet"
    edges_path = output_dir / f"{region_id}_edges.parquet"
    pmtiles_path = output_dir / f"{region_id}_infra.pmtiles"

    nodes_table = pa.Table.from_pylist(node_rows, schema=NODES_SCHEMA)
    pq.write_table(nodes_table, nodes_path, compression="zstd")

    edges_table = pa.Table.from_pylist(edge_rows, schema=EDGES_SCHEMA)
    pq.write_table(edges_table, edges_path, compression="zstd")

    runner = tippecanoe_runner or run_tippecanoe
    with tempfile.TemporaryDirectory(prefix="mdq-regional-pmtiles-") as stage_dir:
        stage_root = Path(stage_dir)
        layer_files: dict[str, Path] = {}
        for source_layer, items in layer_features.items():
            geojsonl_path = stage_root / f"{source_layer}.geojsonl"
            with geojsonl_path.open("w", encoding="utf-8") as handle:
                for item in items:
                    handle.write(json.dumps(item, ensure_ascii=False) + "\n")
            layer_files[source_layer] = geojsonl_path
        runner(layer_files=layer_files, output_pmtiles=pmtiles_path, min_zoom=5, max_zoom=14)

    bbox = (
        [0.0, 0.0, 0.0, 0.0]
        if min_lon == float("inf")
        else [round(min_lon, 6), round(min_lat, 6), round(max_lon, 6), round(max_lat, 6)]
    )

    pmtiles_layers = []
    for source_layer in sorted(layer_features):
        spec = REGIONAL_LAYER_SPECS[source_layer]
        pmtiles_layers.append(
            {
                "source_layer": source_layer,
                "domain": spec[0],
                "geometry": _geometry_kind(layer_geom_types.get(source_layer, set())),
                "min_zoom": spec[2],
                "max_zoom": spec[3],
                "presentation_only": spec[1],
                "feature_count": len(layer_features[source_layer]),
            }
        )

    manifest: dict[str, Any] = {
        "schema_version": REGIONAL_MANIFEST_SCHEMA_VERSION,
        "pmtiles_schema": PMTILES_SCHEMA_VERSION,
        "region_id": region_id,
        "version": timestamp,
        "generated_at": timestamp,
        "bbox": bbox,
        "source_registry_id": OSM_SOURCE_REGISTRY_ID,
        "source": OSM_SOURCE_NAME,
        "source_confidence": OSM_SOURCE_CONFIDENCE,
        "attribution": OSM_ATTRIBUTION,
        "license": OSM_LICENSE,
        "artifacts": {
            "pmtiles": {
                "path": pmtiles_path.name,
                "url": f"/api/regions/{region_id}/pmtiles",
                "sha256": _sha256_file(pmtiles_path),
                "size_bytes": pmtiles_path.stat().st_size,
            },
            "nodes": {
                "path": nodes_path.name,
                "url": f"/api/regions/{region_id}/artifacts/{nodes_path.name}",
                "sha256": _sha256_file(nodes_path),
                "size_bytes": nodes_path.stat().st_size,
                "row_count": len(node_rows),
            },
            "edges": {
                "path": edges_path.name,
                "url": f"/api/regions/{region_id}/artifacts/{edges_path.name}",
                "sha256": _sha256_file(edges_path),
                "size_bytes": edges_path.stat().st_size,
                "row_count": len(edge_rows),
            },
        },
        "pmtiles_layers": pmtiles_layers,
    }

    manifest_path = output_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", "utf-8")
    return manifest


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build regional PMTiles + Parquet graph bundle from a regional .osm.pbf file."
    )
    parser.add_argument(
        "--region-id", required=True, help="Target region identifier (e.g. slaskie)"
    )
    parser.add_argument("--pbf", required=True, type=Path, help="Path to regional .osm.pbf file")
    parser.add_argument(
        "--output-dir",
        required=True,
        type=Path,
        help="Destination directory for regional artifacts and manifest.json",
    )
    args = parser.parse_args(argv)
    features = load_pbf_features(args.pbf)
    manifest = build_regional_bundle(
        region_id=args.region_id,
        features=features,
        output_dir=args.output_dir,
    )
    print(
        json.dumps(
            {
                "region_id": manifest["region_id"],
                "nodes": manifest["artifacts"]["nodes"]["row_count"],
                "edges": manifest["artifacts"]["edges"]["row_count"],
                "layers": len(manifest["pmtiles_layers"]),
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
