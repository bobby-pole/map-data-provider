"""Offline CLI and pipeline for building the global `world_infra.pmtiles` preview layer."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import IO, Any

from shapely.geometry import mapping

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

WORLD_LAYERS: tuple[str, ...] = ("power", "telecom", "transport", "water")
MIN_HV_VOLTS = 110_000

WORLD_RELEVANT_TAG_KEYS: tuple[str, ...] = (
    "aeroway",
    "amenity",
    "cable",
    "communication",
    "harbour",
    "industrial",
    "landuse",
    "man_made",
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


def classify_world_tags(tags: dict[str, Any]) -> tuple[str, str] | None:
    """Classify OSM tags into `(world_layer, node_type)` or `None` if excluded."""

    power_tag = tags.get("power")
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


class _StreamingWorldWriter:
    """Streaming GeoJSONL writer for `world_infra.pmtiles`."""

    def __init__(self, *, output_pmtiles: Path, stage_root: Path) -> None:
        self.output_pmtiles = output_pmtiles
        self.stage_root = stage_root
        self._handles: dict[str, IO[str]] = {}
        self.layer_files: dict[str, Path] = {}
        self.layer_counts: dict[str, int] = {layer: 0 for layer in WORLD_LAYERS}

    def _handle(self, layer: str) -> IO[str]:
        handle = self._handles.get(layer)
        if handle is None:
            path = self.stage_root / f"{layer}.geojsonl"
            handle = path.open("w", encoding="utf-8")
            self._handles[layer] = handle
            self.layer_files[layer] = path
        return handle

    def consume(self, feature: RegionalOsmFeature) -> None:
        if feature.geometry.is_empty:
            return
        classified = classify_world_tags(feature.tags)
        if classified is None:
            return
        layer, node_type = classified
        tags = feature.tags
        record = {
            "type": "Feature",
            "id": feature.stable_id,
            "properties": {
                "id": feature.stable_id,
                "domain": layer,
                "node_type": node_type,
                "name": tags.get("name"),
                "voltage": tags.get("voltage"),
                "operator": tags.get("operator"),
                "osm_id": str(feature.osm_id),
                "source": OSM_SOURCE_NAME,
                "source_confidence": OSM_SOURCE_CONFIDENCE,
            },
            "geometry": mapping(feature.geometry),
        }
        self._handle(layer).write(json.dumps(record, ensure_ascii=False) + "\n")
        self.layer_counts[layer] += 1

    def finalize(
        self,
        *,
        tippecanoe_runner: Callable[..., None] | None = None,
        min_zoom: int = 0,
        max_zoom: int = 12,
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

        return {
            "output_pmtiles": str(self.output_pmtiles),
            "sha256": sha256_file(self.output_pmtiles),
            "size_bytes": self.output_pmtiles.stat().st_size,
            "min_zoom": min_zoom,
            "max_zoom": max_zoom,
            "layers": {k: v for k, v in self.layer_counts.items() if v > 0},
        }


def build_world_pmtiles(
    *,
    features: Iterable[RegionalOsmFeature],
    output_pmtiles: Path,
    tippecanoe_runner: Callable[..., None] | None = None,
    min_zoom: int = 0,
    max_zoom: int = 12,
) -> dict[str, Any]:
    """Build `world_infra.pmtiles` (z0-z12) from an iterable of OSM features."""

    assert_osm_registry_eligible()
    with tempfile.TemporaryDirectory(prefix="mdq-world-pmtiles-") as stage_dir:
        writer = _StreamingWorldWriter(output_pmtiles=output_pmtiles, stage_root=Path(stage_dir))
        for feature in features:
            writer.consume(feature)
        return writer.finalize(
            tippecanoe_runner=tippecanoe_runner,
            min_zoom=min_zoom,
            max_zoom=max_zoom,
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
    """Stream `.osm.pbf` directly into `world_infra.pmtiles` (z0-z12)."""

    assert_osm_registry_eligible()
    with tempfile.TemporaryDirectory(prefix="mdq-world-pmtiles-") as stage_dir:
        writer = _StreamingWorldWriter(output_pmtiles=output_pmtiles, stage_root=Path(stage_dir))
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
        )


def upload_to_s3_compatible(
    *,
    file_path: Path,
    s3_uri: str,
    endpoint_url: str | None = None,
) -> None:
    """Upload generated `world_infra.pmtiles` to S3 or Cloudflare R2 using `aws` CLI."""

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
        "application/vnd.pmtiles",
    ]
    if endpoint_url:
        command.extend(["--endpoint-url", endpoint_url])
    subprocess.run(command, check=True, capture_output=True, text=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build global preview archive world_infra.pmtiles (z0-z12) from .osm.pbf."
    )
    parser.add_argument("--pbf", required=True, type=Path, help="Path to source .osm.pbf extract")
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("world_infra.pmtiles"),
        help="Destination PMTiles path (default: world_infra.pmtiles)",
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

    summary = build_world_pmtiles_from_pbf(
        pbf_path=args.pbf,
        output_pmtiles=args.output,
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
