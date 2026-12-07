"""Shared streaming PBF, Geofabrik download, and Tippecanoe helpers for regional/world ETL."""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from shapely import wkb
from shapely.geometry import Polygon
from shapely.geometry.base import BaseGeometry

from geo_pipeline.source_registry import load_source_registry

OSM_SOURCE_REGISTRY_ID = "openstreetmap"
OSM_SOURCE_NAME = "openstreetmap"
OSM_SOURCE_CONFIDENCE = "medium"
OSM_ATTRIBUTION = "© OpenStreetMap contributors"
OSM_LICENSE = "ODbL-1.0"

_VOLTAGE_TOKEN_RE = re.compile(r"^\s*(\d+(?:[.,]\d+)?)\s*(kv|v)?\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class RegionPreset:
    """Static metadata and Geofabrik source configuration for a known region."""

    region_id: str
    pbf_url: str
    bbox: tuple[float, float, float, float]


REGION_PRESETS: dict[str, RegionPreset] = {
    "slaskie": RegionPreset(
        region_id="slaskie",
        pbf_url="https://download.geofabrik.de/europe/poland/slaskie-latest.osm.pbf",
        bbox=(18.03, 49.39, 19.97, 51.1),
    ),
    "poland": RegionPreset(
        region_id="poland",
        pbf_url="https://download.geofabrik.de/europe/poland-latest.osm.pbf",
        bbox=(14.12, 49.00, 24.15, 54.84),
    ),
}


@dataclass(frozen=True)
class RegionalOsmFeature:
    """Normalized OSM element ready for regional or world infrastructure classification."""

    osm_type: str
    osm_id: int | str
    tags: dict[str, Any]
    geometry: BaseGeometry

    @property
    def stable_id(self) -> str:
        return f"osm:{self.osm_type}:{self.osm_id}"


def sha256_file(file_path: Path) -> str:
    """Compute hex SHA-256 digest of a file using 1 MiB streaming chunks."""

    digest = hashlib.sha256()
    with file_path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def assert_osm_registry_eligible() -> None:
    """Verify OpenStreetMap is registered and eligible for public export."""

    registry = load_source_registry()
    sources = {entry["id"]: entry for entry in registry.get("sources", [])}
    osm_entry = sources.get(OSM_SOURCE_REGISTRY_ID)
    if not osm_entry:
        raise ValueError("Source registry does not contain 'openstreetmap'.")
    if osm_entry.get("distribution", {}).get("public_export") != "allowed":
        raise ValueError("Source 'openstreetmap' is not eligible for public export.")


def parse_voltage_volts(raw: Any) -> int | None:
    """Parse an OSM `voltage` tag (including semicolon lists and `kV` units) into max volts."""

    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    max_volts: int | None = None
    for part in text.split(";"):
        match = _VOLTAGE_TOKEN_RE.match(part)
        if not match:
            continue
        value = float(match.group(1).replace(",", "."))
        unit = (match.group(2) or "").lower()
        volts = int(round(value * 1000)) if unit == "kv" else int(round(value))
        if max_volts is None or volts > max_volts:
            max_volts = volts
    return max_volts


def download_pbf_file(
    url: str,
    destination: Path,
    *,
    force: bool = False,
    chunk_size: int = 1024 * 1024,
    timeout_seconds: float = 120.0,
) -> Path:
    """Stream-download a `.osm.pbf` extract to `destination` atomically."""

    if destination.exists() and not force:
        return destination
    destination.parent.mkdir(parents=True, exist_ok=True)
    part_path = destination.with_name(f"{destination.name}.part")
    try:
        with urllib.request.urlopen(url, timeout=timeout_seconds) as response:
            with part_path.open("wb") as handle:
                while True:
                    chunk = response.read(chunk_size)
                    if not chunk:
                        break
                    handle.write(chunk)
        part_path.replace(destination)
    except Exception:
        part_path.unlink(missing_ok=True)
        raise
    return destination


def resolve_pbf_input(
    *,
    region_id: str,
    pbf: Path | None,
    download: bool = False,
    pbf_url: str | None = None,
    output_dir: Path | None = None,
    force_download: bool = False,
) -> Path:
    """Resolve local PBF path or download it from `--pbf-url` / region preset."""

    preset = REGION_PRESETS.get(region_id)
    target_url = pbf_url or (preset.pbf_url if preset else None)
    target_path = pbf
    if target_path is None:
        if not download:
            raise ValueError("--pbf is required unless --download is specified.")
        if output_dir is None:
            raise ValueError("output_dir is required when --pbf is omitted.")
        target_path = output_dir / f"{region_id}-latest.osm.pbf"

    if target_path.exists() and not force_download:
        return target_path

    if download or force_download:
        if not target_url:
            raise ValueError(
                f"No Geofabrik PBF URL configured for region '{region_id}'. Pass --pbf-url."
            )
        return download_pbf_file(target_url, target_path, force=force_download)

    if not target_path.exists():
        raise FileNotFoundError(
            f"PBF file '{target_path}' does not exist. Pass --download to fetch it."
        )
    return target_path


_LINEAR_POWER_VALUES = frozenset({"line", "minor_line", "cable"})


def _is_linear_way(tags: dict[str, str]) -> bool:
    if tags.get("area") == "yes":
        return False
    return bool(
        tags.get("highway")
        or tags.get("railway")
        or tags.get("waterway")
        or tags.get("pipeline")
        or tags.get("power") in _LINEAR_POWER_VALUES
    )


def stream_pbf_features(
    pbf_path: Path,
    consumer: Callable[[RegionalOsmFeature], None],
    *,
    tag_filter: Callable[[dict[str, str]], bool] | None = None,
    key_filter: Sequence[str] | None = None,
    osmium_idx: str = "flex_mem",
    progress_every: int = 50_000,
) -> int:
    """Stream OSM features from `.osm.pbf` via pyosmium without buffering all features in RAM."""

    try:
        import osmium
    except ImportError as exc:
        raise RuntimeError(
            "pyosmium ('osmium') is required to parse .osm.pbf files. "
            "Install it in an offline ETL environment (e.g. `uv pip install osmium`)."
        ) from exc

    wkb_factory = osmium.geom.WKBFactory()
    emitted = 0
    started_at = time.monotonic()

    def _maybe_report_progress() -> None:
        if progress_every > 0 and emitted > 0 and emitted % progress_every == 0:
            elapsed = time.monotonic() - started_at
            print(
                f"[etl] streamed {emitted:,} relevant features ({elapsed:.1f}s)...",
                file=sys.stderr,
                flush=True,
            )

    class _Handler(osmium.SimpleHandler):
        def node(self, n: Any) -> None:
            nonlocal emitted
            if not n.tags:
                return
            tags = {tag.k: tag.v for tag in n.tags}
            if tag_filter is not None and not tag_filter(tags):
                return
            geom = wkb.loads(bytes.fromhex(wkb_factory.create_point(n)))
            consumer(RegionalOsmFeature("node", n.id, tags, geom))
            emitted += 1
            _maybe_report_progress()

        def way(self, w: Any) -> None:
            nonlocal emitted
            if not w.tags or len(w.nodes) < 2:
                return
            tags = {tag.k: tag.v for tag in w.tags}
            if tag_filter is not None and not tag_filter(tags):
                return
            try:
                line = wkb.loads(bytes.fromhex(wkb_factory.create_linestring(w)))
            except Exception:
                return
            if (
                w.is_closed()
                and len(w.nodes) >= 4
                and tags.get("area") != "no"
                and not _is_linear_way(tags)
            ):
                geom: BaseGeometry = Polygon(line.coords)
            else:
                geom = line
            consumer(RegionalOsmFeature("way", w.id, tags, geom))
            emitted += 1
            _maybe_report_progress()

        def area(self, a: Any) -> None:
            nonlocal emitted
            if a.from_way() or not a.tags:
                return
            tags = {tag.k: tag.v for tag in a.tags}
            if tag_filter is not None and not tag_filter(tags):
                return
            try:
                geom = wkb.loads(bytes.fromhex(wkb_factory.create_multipolygon(a)))
            except Exception:
                return
            consumer(RegionalOsmFeature("relation", a.orig_id(), tags, geom))
            emitted += 1
            _maybe_report_progress()

    filters: list[Any] = [osmium.filter.EmptyTagFilter()]
    if key_filter:
        filters.append(osmium.filter.KeyFilter(*key_filter))

    print(
        f"[etl] scanning {pbf_path.name} (idx={osmium_idx})...",
        file=sys.stderr,
        flush=True,
    )
    handler = _Handler()
    handler.apply_file(str(pbf_path), locations=True, idx=osmium_idx, filters=filters)
    elapsed = time.monotonic() - started_at
    print(
        f"[etl] finished PBF scan: {emitted:,} relevant features in {elapsed:.1f}s.",
        file=sys.stderr,
        flush=True,
    )
    return emitted


def load_pbf_features(
    pbf_path: Path,
    *,
    tag_filter: Callable[[dict[str, str]], bool] | None = None,
    osmium_idx: str = "flex_mem",
) -> list[RegionalOsmFeature]:
    """Read OSM features from a `.osm.pbf` file into a list (for small/pilot regions)."""

    collected: list[RegionalOsmFeature] = []
    stream_pbf_features(pbf_path, collected.append, tag_filter=tag_filter, osmium_idx=osmium_idx)
    return collected


def run_tippecanoe(
    *,
    layer_files: dict[str, Path],
    output_pmtiles: Path,
    min_zoom: int = 5,
    max_zoom: int = 14,
    maximum_tile_bytes: int = 2_000_000,
    drop_rate: float = 1.2,
    read_parallel: bool = True,
    temp_dir: Path | None = None,
    extra_args: Sequence[str] = (),
) -> None:
    """Invoke tippecanoe with memory-safe, tile-size-bounded flags to build a PMTiles archive."""

    tippecanoe_bin = shutil.which("tippecanoe")
    if tippecanoe_bin is None:
        raise RuntimeError(
            "tippecanoe binary is required to build PMTiles archives. "
            "Install tippecanoe in your offline ETL environment."
        )

    command = [
        tippecanoe_bin,
        "-o",
        str(output_pmtiles),
        "--force",
        f"--minimum-zoom={min_zoom}",
        f"--maximum-zoom={max_zoom}",
        f"--maximum-tile-bytes={maximum_tile_bytes}",
        f"--drop-rate={drop_rate}",
        "--drop-densest-as-needed",
        "--extend-zooms-if-still-dropping",
        "--no-tiny-polygon-reduction",
        "--attribution",
        OSM_ATTRIBUTION,
    ]
    if read_parallel:
        command.append("--read-parallel")
    if temp_dir is not None:
        command.append(f"--temporary-directory={temp_dir}")
    command.extend(extra_args)
    for source_layer, geojsonl_path in sorted(layer_files.items()):
        command.extend(["-L", f"{source_layer}:{geojsonl_path}"])

    subprocess.run(command, check=True, capture_output=True, text=True)
