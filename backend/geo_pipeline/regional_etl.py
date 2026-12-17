"""Offline regional batch ETL for generating PMTiles (regional_v1) and Parquet graph tables."""

from __future__ import annotations

import argparse
import json
import tempfile
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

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
from geo_pipeline.regional_hexes import (
    DEFAULT_H3_RESOLUTION,
    PrgAreaRecord,
    RegionalHexBuilder,
    load_prg_geojson,
)
from geo_pipeline.regional_pbf import (
    OSM_ATTRIBUTION,
    OSM_LICENSE,
    OSM_SOURCE_CONFIDENCE,
    OSM_SOURCE_NAME,
    OSM_SOURCE_REGISTRY_ID,
    REGION_PRESETS,
    RegionalOsmFeature,
    assert_osm_registry_eligible,
    load_pbf_features,
    parse_voltage_volts,
    resolve_pbf_input,
    run_tippecanoe,
    sha256_file,
    stream_pbf_features,
)
from geo_pipeline.regional_topology import (
    SpatialNodeSnapper,
    derive_power_topology_edges,
)

REGIONAL_MANIFEST_SCHEMA_VERSION = "regional_manifest/v1"
PMTILES_SCHEMA_VERSION = "regional_v1"
DEFAULT_PARQUET_BATCH_SIZE = 50_000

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
POWER_ASSET_VALUES = frozenset({"substation", "plant", "transformer", "switch"})
POWER_SUPPORT_VALUES = frozenset({"tower", "pole", "portal", "utility_pole"})

REGIONAL_RELEVANT_TAG_KEYS: tuple[str, ...] = (
    "aeroway",
    "amenity",
    "bridge",
    "building",
    "cable",
    "communication",
    "emergency",
    "generator:output:heat",
    "generator:source",
    "healthcare",
    "highway",
    "industrial",
    "landuse",
    "man_made",
    "military",
    "office",
    "pipeline",
    "plant:output:heat",
    "plant:source",
    "power",
    "railway",
    "telecom",
    "waterway",
)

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

__all__ = [
    "CORE_REGIONAL_DOMAINS",
    "CRITICAL_DOMAINS",
    "DEFAULT_PARQUET_BATCH_SIZE",
    "EDGES_SCHEMA",
    "NODES_SCHEMA",
    "OSM_ATTRIBUTION",
    "OSM_LICENSE",
    "OSM_SOURCE_CONFIDENCE",
    "OSM_SOURCE_NAME",
    "OSM_SOURCE_REGISTRY_ID",
    "PHYSICAL_EDGE_DOMAINS",
    "PMTILES_SCHEMA_VERSION",
    "REGIONAL_LAYER_SPECS",
    "REGIONAL_MANIFEST_SCHEMA_VERSION",
    "REGION_PRESETS",
    "RegionalOsmFeature",
    "build_regional_bundle",
    "build_regional_bundle_from_pbf",
    "is_relevant_regional_tags",
    "load_pbf_features",
    "main",
    "run_tippecanoe",
]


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


def _is_medical_clinic(tags: dict[str, Any]) -> bool:
    return tags.get("amenity") == "clinic" or tags.get("healthcare") in {"clinic", "centre"}


def is_relevant_regional_tags(tags: dict[str, Any]) -> bool:
    """Fast tag-only pre-filter used while streaming `.osm.pbf` before WKB decoding."""

    power_tag = tags.get("power")
    if isinstance(power_tag, str) and power_tag not in POWER_SUPPORT_VALUES:
        if power_tag in POWER_LINE_VALUES or power_tag in POWER_ASSET_VALUES:
            return True
    if _is_medical_clinic(tags):
        return True
    return any(classifier(tags) is not None for _, classifier in _DOMAIN_CLASSIFIERS)


def is_relevant_regional_or_building_tags(tags: dict[str, Any]) -> bool:
    """Tag pre-filter including `building=*` centroids for H3 exposure counting."""

    building_val = tags.get("building")
    if isinstance(building_val, str) and building_val and building_val != "no":
        return True
    return is_relevant_regional_tags(tags)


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

    if _is_medical_clinic(tags):
        return "emergency_facilities", "emergency", "clinic", False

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


class _StreamingRegionalWriter:
    """Memory-bounded streaming accumulator for regional GeoJSONL + Parquet artifacts."""

    def __init__(
        self,
        *,
        region_id: str,
        output_dir: Path,
        stage_root: Path,
        batch_size: int = DEFAULT_PARQUET_BATCH_SIZE,
        h3_resolution: int = DEFAULT_H3_RESOLUTION,
    ) -> None:
        self.region_id = region_id
        self.output_dir = output_dir
        self.stage_root = stage_root
        self.batch_size = max(1, batch_size)

        self.nodes_path = output_dir / f"{region_id}_nodes.parquet"
        self.edges_path = output_dir / f"{region_id}_edges.parquet"
        self.pmtiles_path = output_dir / f"{region_id}_infra.pmtiles"
        self.edge_spool_path = stage_root / "edge_candidates.jsonl"

        self._nodes_writer = pq.ParquetWriter(self.nodes_path, NODES_SCHEMA, compression="zstd")
        self._edge_spool_handle: IO[str] = self.edge_spool_path.open("w", encoding="utf-8")
        self._layer_handles: dict[str, IO[str]] = {}
        self.layer_files: dict[str, Path] = {}
        self.layer_counts: dict[str, int] = {}
        self.layer_geom_types: dict[str, set[str]] = {}

        self._node_batch: list[dict[str, Any]] = []
        self.node_count = 0
        self.edge_count = 0
        self.node_coord_index: dict[tuple[str, tuple[float, float]], str] = {}
        self.node_snapper = SpatialNodeSnapper()
        self.hex_builder = RegionalHexBuilder(aoi_id=region_id, resolution=h3_resolution)

        self.min_lon = float("inf")
        self.min_lat = float("inf")
        self.max_lon = float("-inf")
        self.max_lat = float("-inf")

    def _layer_handle(self, source_layer: str) -> IO[str]:
        handle = self._layer_handles.get(source_layer)
        if handle is None:
            geojsonl_path = self.stage_root / f"{source_layer}.geojsonl"
            handle = geojsonl_path.open("w", encoding="utf-8")
            self._layer_handles[source_layer] = handle
            self.layer_files[source_layer] = geojsonl_path
            self.layer_counts[source_layer] = 0
        return handle

    def _flush_nodes(self) -> None:
        if not self._node_batch:
            return
        self._nodes_writer.write_table(pa.Table.from_pylist(self._node_batch, schema=NODES_SCHEMA))
        self._node_batch.clear()

    def consume(self, feature: RegionalOsmFeature) -> None:
        if feature.geometry.is_empty:
            return
        building_tag = feature.tags.get("building")
        has_building = isinstance(building_tag, str) and bool(building_tag) and building_tag != "no"
        classified = _classify_feature(feature)
        if classified is None:
            if has_building:
                rep_pt = (
                    feature.geometry
                    if feature.geometry.geom_type == "Point"
                    else feature.geometry.representative_point()
                )
                self.hex_builder.add_building(float(rep_pt.x), float(rep_pt.y))
            return
        source_layer, domain, node_type, presentation_only = classified
        stable_id = feature.stable_id
        bounds = feature.geometry.bounds
        self.min_lon = min(self.min_lon, bounds[0])
        self.min_lat = min(self.min_lat, bounds[1])
        self.max_lon = max(self.max_lon, bounds[2])
        self.max_lat = max(self.max_lat, bounds[3])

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
                "osm_id": str(feature.osm_id),
                "presentation_only": presentation_only,
                "source": OSM_SOURCE_NAME,
                "source_confidence": OSM_SOURCE_CONFIDENCE,
            },
            "geometry": mapping(feature.geometry),
        }
        self._layer_handle(source_layer).write(
            json.dumps(geojson_feature, ensure_ascii=False) + "\n"
        )
        self.layer_counts[source_layer] += 1
        self.layer_geom_types.setdefault(source_layer, set()).add(feature.geometry.geom_type)

        if presentation_only:
            return

        is_line = feature.geometry.geom_type in {"LineString", "MultiLineString"}
        if is_line and domain in PHYSICAL_EDGE_DOMAINS:
            for line in _iter_linestrings(feature.geometry):
                if len(line.coords) < 2:
                    continue
                self.hex_builder.add_corridor_line(
                    domain=domain,
                    relation=node_type,
                    line=line,
                )
                self._edge_spool_handle.write(
                    json.dumps(
                        {
                            "stable_id": stable_id,
                            "domain": domain,
                            "node_type": node_type,
                            "wkb_hex": wkb.dumps(line).hex(),
                            "props": props_json,
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
            return

        rep_point = (
            feature.geometry
            if feature.geometry.geom_type == "Point"
            else feature.geometry.representative_point()
        )
        lon = float(rep_point.x)
        lat = float(rep_point.y)
        self.node_coord_index[(domain, _coord_key(lon, lat))] = stable_id
        self.hex_builder.add_node(lon, lat, critical=bool(domain in CRITICAL_DOMAINS))
        if has_building:
            self.hex_builder.add_building(lon, lat)
        self.node_snapper.add_node(
            domain=domain,
            stable_id=stable_id,
            node_type=node_type,
            tags=tags,
            geom_4326=feature.geometry,
            rep_lon=lon,
            rep_lat=lat,
        )
        self._node_batch.append(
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
        self.node_count += 1
        if len(self._node_batch) >= self.batch_size:
            self._flush_nodes()

    def _write_edges_parquet(self) -> None:
        self._edge_spool_handle.close()
        self.node_snapper.finalize()
        edges_writer = pq.ParquetWriter(self.edges_path, EDGES_SCHEMA, compression="zstd")
        edge_batch: list[dict[str, Any]] = []
        power_segments: list[tuple[str, str, int | None]] = []
        try:
            with self.edge_spool_path.open("r", encoding="utf-8") as handle:
                for raw_line in handle:
                    if not raw_line.strip():
                        continue
                    record = json.loads(raw_line)
                    line = wkb.loads(bytes.fromhex(record["wkb_hex"]))
                    coords = list(line.coords)
                    if len(coords) < 2:
                        continue
                    domain = record["domain"]
                    start_lon, start_lat = float(coords[0][0]), float(coords[0][1])
                    end_lon, end_lat = float(coords[-1][0]), float(coords[-1][1])
                    start_key = _coord_key(start_lon, start_lat)
                    end_key = _coord_key(end_lon, end_lat)

                    src_id = (
                        self.node_coord_index.get((domain, start_key))
                        or self.node_snapper.snap_endpoint(domain, start_lon, start_lat)
                        or self.node_snapper.junction_id(domain, start_lon, start_lat)
                    )
                    dst_id = (
                        self.node_coord_index.get((domain, end_key))
                        or self.node_snapper.snap_endpoint(domain, end_lon, end_lat)
                        or self.node_snapper.junction_id(domain, end_lon, end_lat)
                    )
                    props_dict = json.loads(record["props"])
                    props_dict["edge_id"] = record["stable_id"]
                    if domain == "power":
                        power_segments.append(
                            (src_id, dst_id, parse_voltage_volts(props_dict.get("voltage")))
                        )

                    edge_batch.append(
                        {
                            "src_id": src_id,
                            "dst_id": dst_id,
                            "relation": record["node_type"],
                            "domain": domain,
                            "weight": float(line.length),
                            "geom_wkb": wkb.dumps(line),
                            "geom_wkt": wkt.dumps(line),
                            "source": OSM_SOURCE_NAME,
                            "source_confidence": OSM_SOURCE_CONFIDENCE,
                            "props": json.dumps(props_dict, ensure_ascii=False),
                        }
                    )
                    self.edge_count += 1
                    if len(edge_batch) >= self.batch_size:
                        edges_writer.write_table(
                            pa.Table.from_pylist(edge_batch, schema=EDGES_SCHEMA)
                        )
                        edge_batch.clear()

            for topo_edge in derive_power_topology_edges(
                snapper=self.node_snapper,
                power_segments=power_segments,
            ):
                edge_batch.append(topo_edge)
                self.edge_count += 1
                if len(edge_batch) >= self.batch_size:
                    edges_writer.write_table(pa.Table.from_pylist(edge_batch, schema=EDGES_SCHEMA))
                    edge_batch.clear()

            if edge_batch or self.edge_count == 0:
                edges_writer.write_table(pa.Table.from_pylist(edge_batch, schema=EDGES_SCHEMA))
        finally:
            edges_writer.close()

    def finalize(
        self,
        *,
        tippecanoe_runner: Callable[..., None] | None = None,
        generated_at: str | None = None,
        bbox: Sequence[float] | None = None,
        prg_records: Iterable[PrgAreaRecord] = (),
        worldpop_raster: Path | None = None,
    ) -> dict[str, Any]:
        for handle in self._layer_handles.values():
            handle.close()
        self._layer_handles.clear()

        try:
            if self._node_batch or self.node_count == 0:
                self._nodes_writer.write_table(
                    pa.Table.from_pylist(self._node_batch, schema=NODES_SCHEMA)
                )
                self._node_batch.clear()
        finally:
            self._nodes_writer.close()

        self._write_edges_parquet()

        if tippecanoe_runner is not None:
            tippecanoe_runner(
                layer_files=self.layer_files,
                output_pmtiles=self.pmtiles_path,
                min_zoom=5,
                max_zoom=14,
            )
        else:
            tippecanoe_tmp = self.stage_root / "tippecanoe-tmp"
            tippecanoe_tmp.mkdir(parents=True, exist_ok=True)
            run_tippecanoe(
                layer_files=self.layer_files,
                output_pmtiles=self.pmtiles_path,
                min_zoom=5,
                max_zoom=14,
                temp_dir=tippecanoe_tmp,
            )

        timestamp = generated_at or datetime.now(UTC).isoformat().replace("+00:00", "Z")
        resolved_bbox = _resolve_manifest_bbox(
            region_id=self.region_id,
            explicit_bbox=bbox,
            min_lon=self.min_lon,
            min_lat=self.min_lat,
            max_lon=self.max_lon,
            max_lat=self.max_lat,
        )

        archive_max_zoom = _read_pmtiles_max_zoom(self.pmtiles_path, fallback=14)
        pmtiles_layers = []
        for source_layer in sorted(self.layer_files):
            spec = REGIONAL_LAYER_SPECS[source_layer]
            pmtiles_layers.append(
                {
                    "source_layer": source_layer,
                    "domain": spec[0],
                    "geometry": _geometry_kind(self.layer_geom_types.get(source_layer, set())),
                    "min_zoom": spec[2],
                    "max_zoom": max(spec[3], archive_max_zoom),
                    "presentation_only": spec[1],
                    "feature_count": self.layer_counts[source_layer],
                }
            )

        manifest: dict[str, Any] = {
            "schema_version": REGIONAL_MANIFEST_SCHEMA_VERSION,
            "pmtiles_schema": PMTILES_SCHEMA_VERSION,
            "region_id": self.region_id,
            "version": timestamp,
            "generated_at": timestamp,
            "bbox": resolved_bbox,
            "source_registry_id": OSM_SOURCE_REGISTRY_ID,
            "source": OSM_SOURCE_NAME,
            "source_confidence": OSM_SOURCE_CONFIDENCE,
            "attribution": OSM_ATTRIBUTION,
            "license": OSM_LICENSE,
            "artifacts": {
                "pmtiles": {
                    "path": self.pmtiles_path.name,
                    "url": f"/api/regions/{self.region_id}/pmtiles",
                    "sha256": sha256_file(self.pmtiles_path),
                    "size_bytes": self.pmtiles_path.stat().st_size,
                },
                "nodes": {
                    "path": self.nodes_path.name,
                    "url": f"/api/regions/{self.region_id}/artifacts/{self.nodes_path.name}",
                    "sha256": sha256_file(self.nodes_path),
                    "size_bytes": self.nodes_path.stat().st_size,
                    "row_count": self.node_count,
                },
                "edges": {
                    "path": self.edges_path.name,
                    "url": f"/api/regions/{self.region_id}/artifacts/{self.edges_path.name}",
                    "sha256": sha256_file(self.edges_path),
                    "size_bytes": self.edges_path.stat().st_size,
                    "row_count": self.edge_count,
                },
            },
            "pmtiles_layers": pmtiles_layers,
        }

        hex_summary = self.hex_builder.write_parquets(
            output_dir=self.output_dir,
            prg_records=prg_records,
            worldpop_raster=worldpop_raster,
        )
        manifest["artifacts"]["hexes"] = {
            "path": hex_summary["hexes_path"].name,
            "url": f"/api/regions/{self.region_id}/artifacts/{hex_summary['hexes_path'].name}",
            "sha256": sha256_file(hex_summary["hexes_path"]),
            "size_bytes": hex_summary["hexes_path"].stat().st_size,
            "row_count": hex_summary["hex_count"],
        }
        manifest["artifacts"]["hex_edges"] = {
            "path": hex_summary["hex_edges_path"].name,
            "url": f"/api/regions/{self.region_id}/artifacts/{hex_summary['hex_edges_path'].name}",
            "sha256": sha256_file(hex_summary["hex_edges_path"]),
            "size_bytes": hex_summary["hex_edges_path"].stat().st_size,
            "row_count": hex_summary["hex_edge_count"],
        }
        manifest["artifacts"]["prg"] = {
            "path": hex_summary["prg_path"].name,
            "url": f"/api/regions/{self.region_id}/artifacts/{hex_summary['prg_path'].name}",
            "sha256": sha256_file(hex_summary["prg_path"]),
            "size_bytes": hex_summary["prg_path"].stat().st_size,
            "row_count": hex_summary["prg_count"],
        }

        manifest_path = self.output_dir / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", "utf-8")
        return manifest


def _read_pmtiles_max_zoom(pmtiles_path: Path, *, fallback: int) -> int:
    """Read max_zoom from a PMTiles v3 header (byte 101) when available."""
    try:
        with pmtiles_path.open("rb") as handle:
            header = handle.read(102)
    except OSError:
        return fallback
    if len(header) >= 102 and header[:7] == b"PMTiles" and header[7] == 3:
        return max(fallback, int(header[101]))
    return fallback


def _resolve_manifest_bbox(
    *,
    region_id: str,
    explicit_bbox: Sequence[float] | None,
    min_lon: float,
    min_lat: float,
    max_lon: float,
    max_lat: float,
) -> list[float]:
    if explicit_bbox is not None:
        return [round(float(value), 6) for value in explicit_bbox]
    preset = REGION_PRESETS.get(region_id)
    if preset is not None and region_id == "poland":
        return list(preset.bbox)
    if min_lon == float("inf"):
        return list(preset.bbox) if preset is not None else [0.0, 0.0, 0.0, 0.0]
    return [round(min_lon, 6), round(min_lat, 6), round(max_lon, 6), round(max_lat, 6)]


def build_regional_bundle(
    *,
    region_id: str,
    features: Iterable[RegionalOsmFeature],
    output_dir: Path,
    tippecanoe_runner: Callable[..., None] | None = None,
    generated_at: str | None = None,
    bbox: Sequence[float] | None = None,
    batch_size: int = DEFAULT_PARQUET_BATCH_SIZE,
    h3_resolution: int = DEFAULT_H3_RESOLUTION,
    prg_records: Iterable[PrgAreaRecord] = (),
    prg_geojson: Path | None = None,
    worldpop_raster: Path | None = None,
) -> dict[str, Any]:
    """Generate `{region}_infra.pmtiles`, Parquet graph/hex/PRG tables, and `manifest.json`."""

    assert_osm_registry_eligible()
    output_dir.mkdir(parents=True, exist_ok=True)
    resolved_prg = list(prg_records)
    if not resolved_prg and prg_geojson is not None and prg_geojson.exists():
        resolved_prg = load_prg_geojson(prg_geojson)
    with tempfile.TemporaryDirectory(prefix="mdq-regional-stage-") as stage_dir:
        writer = _StreamingRegionalWriter(
            region_id=region_id,
            output_dir=output_dir,
            stage_root=Path(stage_dir),
            batch_size=batch_size,
            h3_resolution=h3_resolution,
        )
        for feature in features:
            writer.consume(feature)
        return writer.finalize(
            tippecanoe_runner=tippecanoe_runner,
            generated_at=generated_at,
            bbox=bbox,
            prg_records=resolved_prg,
            worldpop_raster=worldpop_raster,
        )


def build_regional_bundle_from_pbf(
    *,
    region_id: str,
    pbf_path: Path,
    output_dir: Path,
    tippecanoe_runner: Callable[..., None] | None = None,
    generated_at: str | None = None,
    bbox: Sequence[float] | None = None,
    batch_size: int = DEFAULT_PARQUET_BATCH_SIZE,
    osmium_idx: str = "flex_mem",
    h3_resolution: int = DEFAULT_H3_RESOLUTION,
    prg_geojson: Path | None = None,
    worldpop_raster: Path | None = None,
    count_buildings: bool = True,
) -> dict[str, Any]:
    """Stream `.osm.pbf` directly into regional PMTiles + Parquet artifacts with bounded RAM."""

    assert_osm_registry_eligible()
    output_dir.mkdir(parents=True, exist_ok=True)
    resolved_prg = load_prg_geojson(prg_geojson) if prg_geojson and prg_geojson.exists() else []
    with tempfile.TemporaryDirectory(prefix="mdq-regional-stage-") as stage_dir:
        writer = _StreamingRegionalWriter(
            region_id=region_id,
            output_dir=output_dir,
            stage_root=Path(stage_dir),
            batch_size=batch_size,
            h3_resolution=h3_resolution,
        )
        stream_pbf_features(
            pbf_path,
            writer.consume,
            tag_filter=(
                is_relevant_regional_or_building_tags
                if count_buildings
                else is_relevant_regional_tags
            ),
            key_filter=REGIONAL_RELEVANT_TAG_KEYS,
            osmium_idx=osmium_idx,
        )
        return writer.finalize(
            tippecanoe_runner=tippecanoe_runner,
            generated_at=generated_at,
            bbox=bbox,
            prg_records=resolved_prg,
            worldpop_raster=worldpop_raster,
        )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build regional PMTiles + Parquet graph bundle from a regional .osm.pbf file."
    )
    parser.add_argument(
        "--region-id", required=True, help="Target region identifier (e.g. slaskie, poland)"
    )
    parser.add_argument(
        "--pbf",
        type=Path,
        default=None,
        help="Path to regional .osm.pbf file (optional when --download is set)",
    )
    parser.add_argument(
        "--output-dir",
        required=True,
        type=Path,
        help="Destination directory for regional artifacts and manifest.json",
    )
    parser.add_argument(
        "--download",
        action="store_true",
        help="Download regional .osm.pbf from Geofabrik preset or --pbf-url if missing",
    )
    parser.add_argument(
        "--force-download",
        action="store_true",
        help="Re-download .osm.pbf even if local file already exists",
    )
    parser.add_argument(
        "--pbf-url",
        default=None,
        help="Override Geofabrik PBF URL for --download",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_PARQUET_BATCH_SIZE,
        help="Parquet write batch size (default: 50000)",
    )
    parser.add_argument(
        "--osmium-idx",
        default="flex_mem",
        help="pyosmium node location index type (default: flex_mem)",
    )
    parser.add_argument(
        "--h3-resolution",
        type=int,
        default=DEFAULT_H3_RESOLUTION,
        help=f"H3 hex resolution for exposure aggregation (default: {DEFAULT_H3_RESOLUTION})",
    )
    parser.add_argument(
        "--prg-geojson",
        type=Path,
        default=None,
        help="Optional PRG powiat/gmina GeoJSON path for administrative mapping",
    )
    parser.add_argument(
        "--worldpop-raster",
        type=Path,
        default=None,
        help="Optional WorldPop GeoTIFF path for population sampling per H3 hex",
    )
    parser.add_argument(
        "--no-count-buildings",
        action="store_true",
        help="Skip OSM building=* centroid counting during PBF streaming",
    )
    args = parser.parse_args(argv)

    pbf_path = resolve_pbf_input(
        region_id=args.region_id,
        pbf=args.pbf,
        download=args.download,
        pbf_url=args.pbf_url,
        output_dir=args.output_dir,
        force_download=args.force_download,
    )
    manifest = build_regional_bundle_from_pbf(
        region_id=args.region_id,
        pbf_path=pbf_path,
        output_dir=args.output_dir,
        batch_size=args.batch_size,
        osmium_idx=args.osmium_idx,
        h3_resolution=args.h3_resolution,
        prg_geojson=args.prg_geojson,
        worldpop_raster=args.worldpop_raster,
        count_buildings=not args.no_count_buildings,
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
