"""Fetchers and parsers for lightweight global infrastructure datasets.

Provides normalized features for:
- TeleGeography Submarine Cable Map (cables + landing points)
- OurAirports (large & medium airports with IATA/ICAO)
- NGA World Port Index (major maritime ports)
- WRI Global Power Plant Database (power plants with MW & primary fuel)
"""

from __future__ import annotations

import csv
import json
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from shapely.geometry import LineString, MultiLineString, Point, shape
from shapely.geometry.base import BaseGeometry

TELEGEOGRAPHY_CABLES_URL = "https://www.submarinecablemap.com/api/v3/cable/cable-geo.json"
TELEGEOGRAPHY_LANDING_POINTS_URL = (
    "https://www.submarinecablemap.com/api/v3/landing-point/landing-point-geo.json"
)
OURAIRPORTS_CSV_URL = "https://davidmegginson.github.io/ourairports-data/airports.csv"
WPI_CSV_URL = "https://raw.githubusercontent.com/UNECE/AIS/master/wpi_12nm_bounding_box_port.csv"
WRI_POWER_PLANTS_CSV_URL = (
    "https://raw.githubusercontent.com/wri/global-power-plant-database/"
    "master/output_database/global_power_plant_database.csv"
)

DEFAULT_SOURCE_URLS: dict[str, tuple[str, str]] = {
    "telegeography_cables": (
        TELEGEOGRAPHY_CABLES_URL,
        "telegeography_cables.geojson",
    ),
    "telegeography_landing_points": (
        TELEGEOGRAPHY_LANDING_POINTS_URL,
        "telegeography_landing_points.geojson",
    ),
    "ourairports": (OURAIRPORTS_CSV_URL, "ourairports.csv"),
    "wpi_ports": (WPI_CSV_URL, "world_port_index.csv"),
    "wri_power_plants": (
        WRI_POWER_PLANTS_CSV_URL,
        "global_power_plant_database.csv",
    ),
}

_AIRPORT_TYPES = frozenset({"large_airport", "medium_airport"})


@dataclass(frozen=True)
class WorldFeatureRecord:
    """Normalized global infrastructure record for PMTiles and FTS5 indexing."""

    feature_id: str
    domain: str
    node_type: str
    name: str | None
    geometry: BaseGeometry
    source: str
    source_confidence: str = "high"
    country: str | None = None
    operator: str | None = None
    voltage: str | None = None
    voltage_kv: float | None = None
    capacity_mw: float | None = None
    plant_source: str | None = None
    extra_props: dict[str, Any] = field(default_factory=dict)
    search_keywords: str | None = None

    def to_geojson_feature(self) -> dict[str, Any]:
        from shapely.geometry import mapping

        props: dict[str, Any] = {
            "id": self.feature_id,
            "domain": self.domain,
            "node_type": self.node_type,
            "name": self.name,
            "country": self.country,
            "operator": self.operator,
            "voltage": self.voltage,
            "voltage_kv": self.voltage_kv,
            "capacity_mw": self.capacity_mw,
            "plant_source": self.plant_source,
            "source": self.source,
            "source_confidence": self.source_confidence,
        }
        for key, value in self.extra_props.items():
            if value is not None:
                props[key] = value
        # Strip None values to keep vector tiles compact
        compact_props = {k: v for k, v in props.items() if v is not None}
        return {
            "type": "Feature",
            "id": self.feature_id,
            "properties": compact_props,
            "geometry": mapping(self.geometry),
        }


def _clean_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def _clean_float(value: Any) -> float | None:
    text = _clean_str(value)
    if text is None:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def download_world_sources(
    sources_dir: Path,
    *,
    force: bool = False,
    timeout_seconds: int = 120,
) -> dict[str, Path]:
    """Download lightweight global datasets into `sources_dir` if missing."""

    sources_dir.mkdir(parents=True, exist_ok=True)
    downloaded: dict[str, Path] = {}
    headers = {"User-Agent": "SteelSentinel-MDQL/1.0"}
    for key, (url, filename) in DEFAULT_SOURCE_URLS.items():
        dest = sources_dir / filename
        if dest.exists() and dest.stat().st_size > 0 and not force:
            downloaded[key] = dest
            continue
        req = urllib.request.Request(url, headers=headers)
        tmp_dest = dest.with_suffix(dest.suffix + ".part")
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            with tmp_dest.open("wb") as out:
                while True:
                    chunk = resp.read(1024 * 256)
                    if not chunk:
                        break
                    out.write(chunk)
        tmp_dest.replace(dest)
        downloaded[key] = dest
    return downloaded


def iter_telegeography_cables(path: Path) -> Iterator[WorldFeatureRecord]:
    """Parse TeleGeography `cable-geo.json` into `telecom / cable_submarine` records."""

    data = json.loads(path.read_text("utf-8"))
    for idx, feat in enumerate(data.get("features", [])):
        geom_raw = feat.get("geometry")
        if not geom_raw:
            continue
        geom = shape(geom_raw)
        if geom.is_empty or not isinstance(geom, (LineString, MultiLineString)):
            continue
        props = feat.get("properties") or {}
        raw_id = _clean_str(props.get("id") or feat.get("id") or idx)
        name = _clean_str(props.get("name")) or f"Submarine Cable {raw_id}"
        yield WorldFeatureRecord(
            feature_id=f"tg:cable:{raw_id}",
            domain="telecom",
            node_type="cable_submarine",
            name=name,
            geometry=geom,
            source="telegeography",
            source_confidence="high",
            operator=_clean_str(props.get("owners")),
            search_keywords=_clean_str(props.get("slug")),
        )


def iter_telegeography_landing_points(path: Path) -> Iterator[WorldFeatureRecord]:
    """Parse TeleGeography `landing-point-geo.json` into `telecom / landing_point`."""

    data = json.loads(path.read_text("utf-8"))
    for idx, feat in enumerate(data.get("features", [])):
        geom_raw = feat.get("geometry")
        if not geom_raw:
            continue
        geom = shape(geom_raw)
        if geom.is_empty:
            continue
        props = feat.get("properties") or {}
        raw_id = _clean_str(props.get("id") or feat.get("id") or idx)
        name = _clean_str(props.get("name"))
        if not name:
            continue
        country = _clean_str(props.get("country"))
        yield WorldFeatureRecord(
            feature_id=f"tg:lp:{raw_id}",
            domain="telecom",
            node_type="landing_point",
            name=name,
            geometry=geom,
            source="telegeography",
            source_confidence="high",
            country=country,
        )


def iter_ourairports(path: Path) -> Iterator[WorldFeatureRecord]:
    """Parse OurAirports CSV (large & medium airports) into `transport / airport`."""

    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            airport_type = _clean_str(row.get("type"))
            if airport_type not in _AIRPORT_TYPES:
                continue
            lat = _clean_float(row.get("latitude_deg"))
            lon = _clean_float(row.get("longitude_deg"))
            if lat is None or lon is None:
                continue
            ident = _clean_str(row.get("ident")) or _clean_str(row.get("id"))
            if not ident:
                continue
            name = _clean_str(row.get("name")) or ident
            iata = _clean_str(row.get("iata_code"))
            icao = _clean_str(row.get("icao_code")) or _clean_str(row.get("gps_code"))
            municipality = _clean_str(row.get("municipality"))
            keywords_parts = [
                p for p in (iata, icao, ident, municipality, row.get("keywords")) if p
            ]
            yield WorldFeatureRecord(
                feature_id=f"oa:airport:{ident}",
                domain="transport",
                node_type="airport",
                name=name,
                geometry=Point(lon, lat),
                source="ourairports",
                source_confidence="high",
                country=_clean_str(row.get("iso_country")),
                extra_props={
                    "iata": iata,
                    "icao": icao,
                    "airport_class": airport_type,
                },
                search_keywords=" ".join(str(p).strip() for p in keywords_parts if str(p).strip())
                or None,
            )


def _extract_wpi_lon_lat(row: dict[str, Any]) -> tuple[float, float] | None:
    # UpdatedPub150.csv uses Latitude/Longitude; older WPI exports use LATITUDE/LONGITUDE
    lat = _clean_float(row.get("Latitude") or row.get("LATITUDE") or row.get("lat"))
    lon = _clean_float(row.get("Longitude") or row.get("LONGITUDE") or row.get("lon"))
    if lat is None or lon is None:
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    return lon, lat


def iter_world_port_index(path: Path) -> Iterator[WorldFeatureRecord]:
    """Parse NGA World Port Index CSV into `transport / port` records."""

    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        for idx, row in enumerate(reader):
            coords = _extract_wpi_lon_lat(row)
            if coords is None:
                continue
            lon, lat = coords
            port_id = (
                _clean_str(row.get("World Port Index Number"))
                or _clean_str(row.get("INDEX_NO"))
                or str(idx)
            )
            name = (
                _clean_str(row.get("Main Port Name"))
                or _clean_str(row.get("PORT_NAME"))
                or _clean_str(row.get("name"))
            )
            if not name:
                continue
            country = _clean_str(
                row.get("Country Code") or row.get("COUNTRY") or row.get("country")
            )
            harbor_size = _clean_str(row.get("Harbor Size") or row.get("HARBORSIZE"))
            yield WorldFeatureRecord(
                feature_id=f"wpi:port:{port_id}",
                domain="transport",
                node_type="port",
                name=name,
                geometry=Point(lon, lat),
                source="nga_wpi",
                source_confidence="high",
                country=country,
                extra_props={"harbor_size": harbor_size},
                search_keywords=_clean_str(row.get("Alternate Port Name")),
            )


def iter_wri_power_plants(path: Path) -> Iterator[WorldFeatureRecord]:
    """Parse WRI Global Power Plant Database CSV into `power / plant` records."""

    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            lat = _clean_float(row.get("latitude"))
            lon = _clean_float(row.get("longitude"))
            if lat is None or lon is None:
                continue
            gppd_id = _clean_str(row.get("gppd_idnr"))
            name = _clean_str(row.get("name"))
            if not gppd_id or not name:
                continue
            fuel_raw = _clean_str(row.get("primary_fuel"))
            plant_source = fuel_raw.lower() if fuel_raw else None
            node_type = "bess" if plant_source == "storage" else "plant"
            country = _clean_str(row.get("country")) or _clean_str(row.get("country_long"))
            country_long = _clean_str(row.get("country_long"))
            yield WorldFeatureRecord(
                feature_id=f"wri:plant:{gppd_id}",
                domain="power",
                node_type=node_type,
                name=name,
                geometry=Point(lon, lat),
                source="wri_gppd",
                source_confidence="high",
                country=country,
                operator=_clean_str(row.get("owner")),
                capacity_mw=_clean_float(row.get("capacity_mw")),
                plant_source=plant_source,
                search_keywords=country_long,
            )


def iter_world_sources_from_dir(sources_dir: Path) -> Iterator[WorldFeatureRecord]:
    """Yield normalized records from any downloaded global source files in `sources_dir`."""

    cables_path = sources_dir / "telegeography_cables.geojson"
    if cables_path.exists():
        yield from iter_telegeography_cables(cables_path)

    lp_path = sources_dir / "telegeography_landing_points.geojson"
    if lp_path.exists():
        yield from iter_telegeography_landing_points(lp_path)

    airports_path = sources_dir / "ourairports.csv"
    if airports_path.exists():
        yield from iter_ourairports(airports_path)

    wpi_path = sources_dir / "world_port_index.csv"
    if wpi_path.exists():
        yield from iter_world_port_index(wpi_path)

    wri_path = sources_dir / "global_power_plant_database.csv"
    if wri_path.exists():
        yield from iter_wri_power_plants(wri_path)
