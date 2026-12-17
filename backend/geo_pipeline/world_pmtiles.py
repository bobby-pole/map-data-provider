"""Offline CLI and pipeline for building `world_infra.pmtiles`, `world_search.sqlite`, and manifest."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sqlite3
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

from geo_pipeline.regional_pbf import (
    OSM_SOURCE_CONFIDENCE,
    OSM_SOURCE_NAME,
    RegionalOsmFeature,
    assert_osm_registry_eligible,
    parse_voltage_volts,
    run_tippecanoe,
    sha256_file,
    stream_pbf_features,
)
from geo_pipeline.world_sources import (
    WorldFeatureRecord,
    download_world_sources,
    iter_world_sources_from_dir,
)

WORLD_LAYERS: tuple[str, ...] = ("power", "telecom", "transport", "water")
MIN_HV_VOLTS = 110_000

WORLD_RELEVANT_TAG_KEYS: tuple[str, ...] = (
    "addr:country",
    "aeroway",
    "amenity",
    "building",
    "cable",
    "capacity",
    "communication",
    "country",
    "generator:source",
    "harbour",
    "iata",
    "icao",
    "industrial",
    "landuse",
    "man_made",
    "plant:output:electricity",
    "plant:source",
    "power",
    "seamark:type",
    "submarine",
    "telecom",
    "waterway",
)

_TELECOM_VALUES = frozenset({"cable", "data_center", "exchange", "connection_point"})
_COMMUNICATION_VALUES = frozenset({"line", "cable"})
_MAJOR_AERODROME_TYPES = frozenset({"international", "public", "regional"})
_MAJOR_WATER_MAN_MADE = frozenset({"water_works", "wastewater_plant", "desalination_plant"})
_CAPACITY_RE = re.compile(r"^\s*(\d+(?:[.,]\d+)?)\s*(gw|mw|kw|w)?\s*$", re.IGNORECASE)


def parse_capacity_mw(raw: Any) -> float | None:
    """Parse OSM capacity/output string (e.g. '500 MW', '1.2 GW') into megawatts."""

    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    match = _CAPACITY_RE.match(text.split(";")[0])
    if not match:
        return None
    value = float(match.group(1).replace(",", "."))
    unit = (match.group(2) or "mw").lower()
    if unit == "gw":
        return round(value * 1000.0, 3)
    if unit == "mw":
        return round(value, 3)
    if unit == "kw":
        return round(value / 1000.0, 3)
    if unit == "w":
        return round(value / 1_000_000.0, 6)
    return None


def classify_world_tags(tags: dict[str, Any]) -> tuple[str, str] | None:
    """Classify OSM tags into `(world_layer, node_type)` or `None` if excluded."""

    power_tag = tags.get("power")
    plant_source = str(tags.get("plant:source") or tags.get("generator:source") or "").lower()
    if power_tag == "storage" or (
        power_tag in {"plant", "generator"} and "battery" in plant_source
    ):
        return "power", "bess"
    if power_tag == "plant":
        return "power", "plant"
    if power_tag in {"line", "cable"}:
        volts = parse_voltage_volts(tags.get("voltage"))
        if volts is not None and volts >= MIN_HV_VOLTS:
            return "power", str(power_tag)
    if power_tag == "substation":
        volts = parse_voltage_volts(tags.get("voltage"))
        if (volts is not None and volts >= MIN_HV_VOLTS) or tags.get(
            "substation"
        ) == "transmission":
            return "power", "substation"

    if tags.get("building") == "data_center" or tags.get("industrial") == "data_center":
        return "telecom", "data_center"

    telecom_tag = tags.get("telecom")
    communication_tag = tags.get("communication")
    if (
        tags.get("seamark:type") == "cable_submarine"
        or (
            tags.get("submarine") == "yes"
            and (
                telecom_tag is not None
                or communication_tag is not None
                or tags.get("cable") is not None
            )
        )
        or telecom_tag in _TELECOM_VALUES
        or communication_tag in _COMMUNICATION_VALUES
    ):
        node_type = str(telecom_tag or communication_tag or tags.get("seamark:type") or "cable")
        return "telecom", node_type

    if tags.get("aeroway") == "aerodrome":
        is_major = bool(
            tags.get("iata")
            or tags.get("icao")
            or tags.get("aerodrome") in _MAJOR_AERODROME_TYPES
            or tags.get("aerodrome:type") in _MAJOR_AERODROME_TYPES
        )
        if is_major:
            return "transport", "airport"

    if (
        tags.get("harbour") == "yes"
        or tags.get("landuse") == "port"
        or tags.get("industrial") == "port"
        or tags.get("seamark:type") == "harbour"
        or tags.get("amenity") == "ferry_terminal"
    ):
        return "transport", "port"

    if tags.get("waterway") == "dam":
        return "water", "dam"
    man_made = tags.get("man_made")
    if man_made in _MAJOR_WATER_MAN_MADE:
        return "water", str(man_made)

    return None


def is_relevant_world_tags(tags: dict[str, Any]) -> bool:
    """Fast tag-only pre-filter for streaming global/continental `.osm.pbf` extracts."""

    return classify_world_tags(tags) is not None


def _osm_feature_to_world_record(feature: RegionalOsmFeature) -> WorldFeatureRecord | None:
    if feature.geometry.is_empty:
        return None
    classified = classify_world_tags(feature.tags)
    if classified is None:
        return None
    layer, node_type = classified
    tags = feature.tags
    volts = parse_voltage_volts(tags.get("voltage"))
    voltage_kv = round(volts / 1000.0, 1) if volts is not None else None
    capacity_mw = parse_capacity_mw(tags.get("plant:output:electricity") or tags.get("capacity"))
    raw_source = tags.get("plant:source") or tags.get("generator:source")
    plant_source = str(raw_source).split(";")[0].strip().lower() if raw_source else None
    country = tags.get("addr:country") or tags.get("country")
    country_norm = str(country).strip().upper() if country else None
    iata = tags.get("iata")
    icao = tags.get("icao")
    keywords = " ".join(str(x).strip() for x in (iata, icao) if x) or None
    return WorldFeatureRecord(
        feature_id=feature.stable_id,
        domain=layer,
        node_type=node_type,
        name=str(tags["name"]).strip() if tags.get("name") else None,
        geometry=feature.geometry,
        source=OSM_SOURCE_NAME,
        source_confidence=OSM_SOURCE_CONFIDENCE,
        country=country_norm,
        operator=str(tags["operator"]).strip() if tags.get("operator") else None,
        voltage=str(tags["voltage"]).strip() if tags.get("voltage") else None,
        voltage_kv=voltage_kv,
        capacity_mw=capacity_mw,
        plant_source=plant_source,
        extra_props={
            "osm_id": str(feature.osm_id),
            "iata": iata,
            "icao": icao,
        },
        search_keywords=keywords,
    )


class _WorldSearchSqliteWriter:
    """Streaming SQLite + FTS5 index builder for global asset search."""

    def __init__(self, output_sqlite: Path) -> None:
        self.output_sqlite = output_sqlite
        self.output_sqlite.parent.mkdir(parents=True, exist_ok=True)
        if self.output_sqlite.exists():
            self.output_sqlite.unlink()
        self.conn = sqlite3.connect(str(self.output_sqlite))
        self.conn.execute("PRAGMA journal_mode = OFF")
        self.conn.execute("PRAGMA synchronous = OFF")
        self.conn.executescript(
            """
            CREATE TABLE world_assets (
                id TEXT PRIMARY KEY,
                domain TEXT NOT NULL,
                node_type TEXT NOT NULL,
                name TEXT NOT NULL,
                country TEXT,
                operator TEXT,
                voltage_kv REAL,
                capacity_mw REAL,
                plant_source TEXT,
                lon REAL NOT NULL,
                lat REAL NOT NULL,
                source TEXT NOT NULL,
                keywords TEXT
            );
            CREATE INDEX idx_world_assets_domain_type ON world_assets(domain, node_type);
            CREATE VIRTUAL TABLE world_assets_fts USING fts5(
                name, country, operator, node_type, keywords,
                content='world_assets', content_rowid='rowid',
                tokenize='unicode61 remove_diacritics 2'
            );
            """
        )
        self._batch: list[tuple[Any, ...]] = []
        self.row_count = 0

    def add(self, record: WorldFeatureRecord) -> None:
        if not record.name:
            return
        pt = record.geometry.representative_point()
        self._batch.append(
            (
                record.feature_id,
                record.domain,
                record.node_type,
                record.name,
                record.country,
                record.operator,
                record.voltage_kv,
                record.capacity_mw,
                record.plant_source,
                round(float(pt.x), 5),
                round(float(pt.y), 5),
                record.source,
                record.search_keywords,
            )
        )
        if len(self._batch) >= 5000:
            self._flush()

    def _flush(self) -> None:
        if not self._batch:
            return
        self.conn.executemany(
            """
            INSERT OR IGNORE INTO world_assets (
                id, domain, node_type, name, country, operator,
                voltage_kv, capacity_mw, plant_source, lon, lat, source, keywords
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            self._batch,
        )
        self.row_count += len(self._batch)
        self._batch.clear()

    def finalize(self) -> int:
        self._flush()
        self.conn.execute("INSERT INTO world_assets_fts(world_assets_fts) VALUES('rebuild')")
        self.conn.commit()
        total = int(self.conn.execute("SELECT COUNT(*) FROM world_assets").fetchone()[0])
        self.conn.close()
        self.row_count = total
        return total


class _StreamingWorldWriter:
    """Streaming GeoJSONL + optional SQLite FTS5 writer for `world_infra.pmtiles`."""

    def __init__(
        self,
        *,
        output_pmtiles: Path,
        stage_root: Path,
        output_sqlite: Path | None = None,
    ) -> None:
        self.output_pmtiles = output_pmtiles
        self.stage_root = stage_root
        self._handles: dict[str, IO[str]] = {}
        self.layer_files: dict[str, Path] = {}
        self.layer_counts: dict[str, int] = {layer: 0 for layer in WORLD_LAYERS}
        self._seen_ids: set[str] = set()
        self._sources_seen: set[str] = set()
        self._sqlite_writer = (
            _WorldSearchSqliteWriter(output_sqlite) if output_sqlite is not None else None
        )

    def _handle(self, layer: str) -> IO[str]:
        handle = self._handles.get(layer)
        if handle is None:
            path = self.stage_root / f"{layer}.geojsonl"
            handle = path.open("w", encoding="utf-8")
            self._handles[layer] = handle
            self.layer_files[layer] = path
        return handle

    def consume(self, feature: RegionalOsmFeature) -> None:
        record = _osm_feature_to_world_record(feature)
        if record is not None:
            self.consume_record(record)

    def consume_record(self, record: WorldFeatureRecord) -> None:
        if record.geometry.is_empty:
            return
        if record.feature_id in self._seen_ids:
            return
        self._seen_ids.add(record.feature_id)
        self._sources_seen.add(record.source)

        geojson_feat = record.to_geojson_feature()
        self._handle(record.domain).write(json.dumps(geojson_feat, ensure_ascii=False) + "\n")
        self.layer_counts[record.domain] = self.layer_counts.get(record.domain, 0) + 1
        if self._sqlite_writer is not None:
            self._sqlite_writer.add(record)

    def finalize(
        self,
        *,
        tippecanoe_runner: Callable[..., None] | None = None,
        min_zoom: int = 0,
        max_zoom: int = 12,
        output_manifest: Path | None = None,
    ) -> dict[str, Any]:
        for handle in self._handles.values():
            handle.close()
        self._handles.clear()

        if not self.layer_files:
            raise ValueError("No world infrastructure features matched the filter criteria.")

        self.output_pmtiles.parent.mkdir(parents=True, exist_ok=True)
        if tippecanoe_runner is not None:
            tippecanoe_runner(
                layer_files=self.layer_files,
                output_pmtiles=self.output_pmtiles,
                min_zoom=min_zoom,
                max_zoom=max_zoom,
            )
        else:
            tippecanoe_tmp = self.stage_root / "tippecanoe-tmp"
            tippecanoe_tmp.mkdir(parents=True, exist_ok=True)
            run_tippecanoe(
                layer_files=self.layer_files,
                output_pmtiles=self.output_pmtiles,
                min_zoom=min_zoom,
                max_zoom=max_zoom,
                temp_dir=tippecanoe_tmp,
            )

        summary: dict[str, Any] = {
            "schema_version": 1,
            "generated_at": datetime.now(UTC).isoformat(),
            "output_pmtiles": str(self.output_pmtiles),
            "sha256": sha256_file(self.output_pmtiles),
            "size_bytes": self.output_pmtiles.stat().st_size,
            "min_zoom": min_zoom,
            "max_zoom": max_zoom,
            "layers": {k: v for k, v in self.layer_counts.items() if v > 0},
            "sources": sorted(self._sources_seen),
        }

        if self._sqlite_writer is not None:
            search_rows = self._sqlite_writer.finalize()
            sqlite_path = self._sqlite_writer.output_sqlite
            summary["output_sqlite"] = str(sqlite_path)
            summary["sqlite_sha256"] = sha256_file(sqlite_path)
            summary["sqlite_size_bytes"] = sqlite_path.stat().st_size
            summary["search_rows"] = search_rows

        if output_manifest is not None:
            output_manifest.parent.mkdir(parents=True, exist_ok=True)
            output_manifest.write_text(json.dumps(summary, indent=2), encoding="utf-8")
            summary["output_manifest"] = str(output_manifest)

        return summary


def build_world_pmtiles(
    *,
    features: Iterable[RegionalOsmFeature],
    output_pmtiles: Path,
    extra_records: Iterable[WorldFeatureRecord] = (),
    output_sqlite: Path | None = None,
    output_manifest: Path | None = None,
    tippecanoe_runner: Callable[..., None] | None = None,
    min_zoom: int = 0,
    max_zoom: int = 12,
) -> dict[str, Any]:
    """Build `world_infra.pmtiles` (z0-z12) from OSM features and optional global records."""

    assert_osm_registry_eligible()
    with tempfile.TemporaryDirectory(prefix="mdq-world-pmtiles-") as stage_dir:
        writer = _StreamingWorldWriter(
            output_pmtiles=output_pmtiles,
            stage_root=Path(stage_dir),
            output_sqlite=output_sqlite,
        )
        for record in extra_records:
            writer.consume_record(record)
        for feature in features:
            writer.consume(feature)
        return writer.finalize(
            tippecanoe_runner=tippecanoe_runner,
            min_zoom=min_zoom,
            max_zoom=max_zoom,
            output_manifest=output_manifest,
        )


def build_world_pmtiles_from_pbf(
    *,
    pbf_path: Path,
    output_pmtiles: Path,
    tippecanoe_runner: Callable[..., None] | None = None,
    min_zoom: int = 0,
    max_zoom: int = 12,
    osmium_idx: str = "flex_mem",
) -> dict[str, Any]:
    """Stream a single `.osm.pbf` directly into `world_infra.pmtiles` (z0-z12)."""

    return build_world_pmtiles_from_sources(
        pbf_paths=[pbf_path],
        output_pmtiles=output_pmtiles,
        tippecanoe_runner=tippecanoe_runner,
        min_zoom=min_zoom,
        max_zoom=max_zoom,
        osmium_idx=osmium_idx,
    )


def build_world_pmtiles_from_sources(
    *,
    pbf_paths: Sequence[Path] = (),
    sources_dir: Path | None = None,
    extra_records: Iterable[WorldFeatureRecord] = (),
    output_pmtiles: Path,
    output_sqlite: Path | None = None,
    output_manifest: Path | None = None,
    tippecanoe_runner: Callable[..., None] | None = None,
    min_zoom: int = 0,
    max_zoom: int = 12,
    osmium_idx: str = "flex_mem",
) -> dict[str, Any]:
    """Build `world_infra.pmtiles` + optional `world_search.sqlite` from PBFs and global sources."""

    assert_osm_registry_eligible()
    with tempfile.TemporaryDirectory(prefix="mdq-world-pmtiles-") as stage_dir:
        writer = _StreamingWorldWriter(
            output_pmtiles=output_pmtiles,
            stage_root=Path(stage_dir),
            output_sqlite=output_sqlite,
        )
        if sources_dir is not None and sources_dir.exists():
            for record in iter_world_sources_from_dir(sources_dir):
                writer.consume_record(record)
        for record in extra_records:
            writer.consume_record(record)
        for pbf_path in pbf_paths:
            stream_pbf_features(
                pbf_path,
                writer.consume,
                tag_filter=is_relevant_world_tags,
                key_filter=WORLD_RELEVANT_TAG_KEYS,
                osmium_idx=osmium_idx,
            )
        return writer.finalize(
            tippecanoe_runner=tippecanoe_runner,
            min_zoom=min_zoom,
            max_zoom=max_zoom,
            output_manifest=output_manifest,
        )


def upload_to_s3_compatible(
    *,
    file_path: Path,
    s3_uri: str,
    endpoint_url: str | None = None,
    content_type: str = "application/vnd.pmtiles",
) -> None:
    """Upload generated artifact to S3 or Cloudflare R2 using `aws` CLI."""

    if not s3_uri.startswith("s3://"):
        raise ValueError(f"Expected s3:// URI, got: {s3_uri}")
    aws_bin = shutil.which("aws")
    if aws_bin is None:
        raise RuntimeError(
            "AWS CLI ('aws') is required for --upload-s3-uri. Install awscli or upload manually."
        )
    command = [
        aws_bin,
        "s3",
        "cp",
        str(file_path),
        s3_uri,
        "--content-type",
        content_type,
    ]
    if endpoint_url:
        command.extend(["--endpoint-url", endpoint_url])
    subprocess.run(command, check=True, capture_output=True, text=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build world_infra.pmtiles (z0-z12), world_search.sqlite, and manifest."
    )
    parser.add_argument(
        "--pbf",
        action="append",
        default=[],
        type=Path,
        help="Path to source .osm.pbf extract (repeatable for multiple regions/continents)",
    )
    parser.add_argument(
        "--sources-dir",
        type=Path,
        default=None,
        help="Directory with global datasets (TeleGeography, OurAirports, WPI, WRI)",
    )
    parser.add_argument(
        "--download-sources",
        action="store_true",
        help="Download missing global datasets into --sources-dir before building",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("world_infra.pmtiles"),
        help="Destination PMTiles path (default: world_infra.pmtiles)",
    )
    parser.add_argument(
        "--sqlite-output",
        type=Path,
        default=None,
        help="Optional destination path for world_search.sqlite (FTS5 index)",
    )
    parser.add_argument(
        "--manifest-output",
        type=Path,
        default=None,
        help="Optional destination path for world_manifest.json",
    )
    parser.add_argument("--min-zoom", type=int, default=0, help="Minimum zoom (default: 0)")
    parser.add_argument("--max-zoom", type=int, default=12, help="Maximum zoom (default: 12)")
    parser.add_argument(
        "--osmium-idx",
        default="flex_mem",
        help="pyosmium node location index type (default: flex_mem)",
    )
    parser.add_argument(
        "--upload-s3-uri",
        default=None,
        help="Optional S3/R2 destination URI (e.g. s3://bucket/world_infra.pmtiles)",
    )
    parser.add_argument(
        "--s3-endpoint-url",
        default=None,
        help="Optional S3-compatible endpoint URL (e.g. Cloudflare R2 endpoint)",
    )
    args = parser.parse_args(argv)

    if not args.pbf and args.sources_dir is None:
        parser.error("Provide at least one --pbf or --sources-dir.")

    if args.download_sources:
        if args.sources_dir is None:
            parser.error("--download-sources requires --sources-dir.")
        download_world_sources(args.sources_dir)

    summary = build_world_pmtiles_from_sources(
        pbf_paths=args.pbf,
        sources_dir=args.sources_dir,
        output_pmtiles=args.output,
        output_sqlite=args.sqlite_output,
        output_manifest=args.manifest_output,
        min_zoom=args.min_zoom,
        max_zoom=args.max_zoom,
        osmium_idx=args.osmium_idx,
    )
    if args.upload_s3_uri:
        upload_to_s3_compatible(
            file_path=args.output,
            s3_uri=args.upload_s3_uri,
            endpoint_url=args.s3_endpoint_url,
        )
        summary["uploaded_to"] = args.upload_s3_uri

    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
