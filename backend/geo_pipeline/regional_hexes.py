"""H3 hex aggregation, PRG administrative mapping, OSM building counts, and WorldPop sampling."""

from __future__ import annotations

import json
import math
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import h3
import pyarrow as pa
import pyarrow.parquet as pq
import rasterio
from shapely import wkb, wkt
from shapely.geometry import LineString, Polygon, shape
from shapely.geometry.base import BaseGeometry
from shapely.strtree import STRtree

DEFAULT_H3_RESOLUTION = 7

HEXES_SCHEMA = pa.schema(
    [
        pa.field("h3_id", pa.string()),
        pa.field("aoi_id", pa.string()),
        pa.field("teryt_powiat", pa.string()),
        pa.field("teryt_gmina", pa.string()),
        pa.field("powiat_name", pa.string()),
        pa.field("gmina_name", pa.string()),
        pa.field("building_count", pa.int64()),
        pa.field("population_est", pa.float64()),
        pa.field("node_count", pa.int64()),
        pa.field("critical_node_count", pa.int64()),
        pa.field("lon", pa.float64()),
        pa.field("lat", pa.float64()),
        pa.field("geom_wkb", pa.binary()),
        pa.field("geom_wkt", pa.string()),
    ]
)

HEX_EDGES_SCHEMA = pa.schema(
    [
        pa.field("src_h3", pa.string()),
        pa.field("dst_h3", pa.string()),
        pa.field("domain", pa.string()),
        pa.field("relation", pa.string()),
        pa.field("weight", pa.float64()),
        pa.field("evidence", pa.string()),
    ]
)

PRG_AREAS_SCHEMA = pa.schema(
    [
        pa.field("teryt_code", pa.string()),
        pa.field("aoi_id", pa.string()),
        pa.field("level", pa.string()),
        pa.field("name", pa.string()),
        pa.field("hex_count", pa.int64()),
        pa.field("building_count", pa.int64()),
        pa.field("population_est", pa.float64()),
        pa.field("geom_wkb", pa.binary()),
        pa.field("geom_wkt", pa.string()),
    ]
)


@dataclass(frozen=True)
class PrgAreaRecord:
    teryt_code: str
    level: str  # "powiat" | "gmina"
    name: str
    geometry: BaseGeometry


def load_prg_geojson(path: Path) -> list[PrgAreaRecord]:
    """Load PRG administrative polygons (`powiat` / `gmina`) from GeoJSON."""

    payload = json.loads(path.read_text("utf-8"))
    records: list[PrgAreaRecord] = []
    for feat in payload.get("features", []):
        geom_raw = feat.get("geometry")
        if not geom_raw:
            continue
        geom = shape(geom_raw)
        if geom.is_empty:
            continue
        props = feat.get("properties") or {}
        teryt = str(
            props.get("teryt_code")
            or props.get("teryt")
            or props.get("prg_id")
            or props.get("JPT_KOD_JE")
            or ""
        ).strip()
        name = str(
            props.get("name") or props.get("JPT_NAZWA_") or props.get("label") or teryt
        ).strip()
        raw_level = str(props.get("level") or props.get("admin_level") or "").strip().lower()
        if raw_level in {"powiat", "6", "county"} or (not raw_level and len(teryt) == 4):
            level = "powiat"
        else:
            level = "gmina"
        if not teryt:
            continue
        records.append(PrgAreaRecord(teryt_code=teryt, level=level, name=name, geometry=geom))
    return records


def _h3_polygon(h3_id: str) -> Polygon:
    # h3.cell_to_boundary returns [(lat, lon), ...]; Shapely expects (lon, lat)
    boundary = h3.cell_to_boundary(h3_id)
    coords = [(float(lon), float(lat)) for lat, lon in boundary]
    if coords[0] != coords[-1]:
        coords.append(coords[0])
    return Polygon(coords)


class RegionalHexBuilder:
    """Streaming accumulator for H3 cells, hex-to-hex corridor edges, PRG mapping, and WorldPop."""

    def __init__(self, *, aoi_id: str, resolution: int = DEFAULT_H3_RESOLUTION) -> None:
        self.aoi_id = aoi_id
        self.resolution = resolution
        self.building_counts: dict[str, int] = defaultdict(int)
        self.node_counts: dict[str, int] = defaultdict(int)
        self.critical_node_counts: dict[str, int] = defaultdict(int)
        self.hex_edge_weights: dict[tuple[str, str, str, str], float] = defaultdict(float)

    def _cell(self, lon: float, lat: float) -> str:
        return str(h3.latlng_to_cell(float(lat), float(lon), self.resolution))

    def add_node(self, lon: float, lat: float, *, critical: bool = False) -> str:
        cell = self._cell(lon, lat)
        self.node_counts[cell] += 1
        if critical:
            self.critical_node_counts[cell] += 1
        return cell

    def add_building(self, lon: float, lat: float) -> str:
        cell = self._cell(lon, lat)
        self.building_counts[cell] += 1
        return cell

    def add_corridor_line(
        self,
        *,
        domain: str,
        relation: str,
        line: LineString,
        sample_step_deg: float = 0.004,
    ) -> None:
        coords = list(line.coords)
        if len(coords) < 2:
            return
        cells_seq: list[str] = []
        for idx in range(len(coords) - 1):
            x0, y0 = float(coords[idx][0]), float(coords[idx][1])
            x1, y1 = float(coords[idx + 1][0]), float(coords[idx + 1][1])
            dist = math.hypot(x1 - x0, y1 - y0)
            steps = max(1, int(math.ceil(dist / sample_step_deg)))
            for step in range(steps + 1):
                t = step / steps
                lon = x0 + (x1 - x0) * t
                lat = y0 + (y1 - y0) * t
                c = self._cell(lon, lat)
                if not cells_seq or cells_seq[-1] != c:
                    cells_seq.append(c)

        for idx in range(len(cells_seq) - 1):
            a = cells_seq[idx]
            b = cells_seq[idx + 1]
            if a == b:
                continue
            src, dst = (a, b) if a < b else (b, a)
            self.hex_edge_weights[(src, dst, domain, relation)] += 1.0

    def active_cells(self) -> list[str]:
        all_cells = (
            set(self.node_counts)
            | set(self.building_counts)
            | {c for src, dst, _, _ in self.hex_edge_weights for c in (src, dst)}
        )
        return sorted(all_cells)

    def write_parquets(
        self,
        *,
        output_dir: Path,
        prg_records: Iterable[PrgAreaRecord] = (),
        worldpop_raster: Path | None = None,
    ) -> dict[str, Any]:
        cells = self.active_cells()
        prg_list = list(prg_records)
        powiats = [r for r in prg_list if r.level == "powiat"]
        gminas = [r for r in prg_list if r.level == "gmina"]
        powiat_tree = STRtree([r.geometry for r in powiats]) if powiats else None
        gmina_tree = STRtree([r.geometry for r in gminas]) if gminas else None

        # Sample WorldPop raster if provided
        pop_by_cell: dict[str, float] = {}
        if worldpop_raster is not None and worldpop_raster.exists() and cells:
            pop_by_cell = _sample_worldpop_for_cells(worldpop_raster, cells)

        prg_hex_counts: dict[str, int] = defaultdict(int)
        prg_bldg_counts: dict[str, int] = defaultdict(int)
        prg_pop_sums: dict[str, float] = defaultdict(float)

        hex_rows: list[dict[str, Any]] = []
        for h3_id in cells:
            lat, lon = h3.cell_to_latlng(h3_id)
            poly = _h3_polygon(h3_id)
            pt = poly.centroid

            t_powiat = None
            n_powiat = None
            if powiat_tree is not None:
                for idx in powiat_tree.query(pt):
                    rec = powiats[int(idx)]
                    if rec.geometry.covers(pt):
                        t_powiat = rec.teryt_code
                        n_powiat = rec.name
                        break

            t_gmina = None
            n_gmina = None
            if gmina_tree is not None:
                for idx in gmina_tree.query(pt):
                    rec = gminas[int(idx)]
                    if rec.geometry.covers(pt):
                        t_gmina = rec.teryt_code
                        n_gmina = rec.name
                        break

            b_count = int(self.building_counts.get(h3_id, 0))
            pop_val = float(pop_by_cell.get(h3_id, 0.0))

            for code in (t_powiat, t_gmina):
                if code:
                    prg_hex_counts[code] += 1
                    prg_bldg_counts[code] += b_count
                    prg_pop_sums[code] += pop_val

            hex_rows.append(
                {
                    "h3_id": h3_id,
                    "aoi_id": self.aoi_id,
                    "teryt_powiat": t_powiat,
                    "teryt_gmina": t_gmina,
                    "powiat_name": n_powiat,
                    "gmina_name": n_gmina,
                    "building_count": b_count,
                    "population_est": round(pop_val, 2),
                    "node_count": int(self.node_counts.get(h3_id, 0)),
                    "critical_node_count": int(self.critical_node_counts.get(h3_id, 0)),
                    "lon": float(lon),
                    "lat": float(lat),
                    "geom_wkb": wkb.dumps(poly),
                    "geom_wkt": wkt.dumps(poly),
                }
            )

        hexes_path = output_dir / f"{self.aoi_id}_hexes.parquet"
        pq.write_table(
            pa.Table.from_pylist(hex_rows, schema=HEXES_SCHEMA),
            hexes_path,
            compression="zstd",
        )

        hex_edge_rows = [
            {
                "src_h3": src,
                "dst_h3": dst,
                "domain": domain,
                "relation": relation,
                "weight": float(weight),
                "evidence": "inferred_from_lines",
            }
            for (src, dst, domain, relation), weight in sorted(self.hex_edge_weights.items())
        ]
        hex_edges_path = output_dir / f"{self.aoi_id}_hex_edges.parquet"
        pq.write_table(
            pa.Table.from_pylist(hex_edge_rows, schema=HEX_EDGES_SCHEMA),
            hex_edges_path,
            compression="zstd",
        )

        prg_rows = [
            {
                "teryt_code": rec.teryt_code,
                "aoi_id": self.aoi_id,
                "level": rec.level,
                "name": rec.name,
                "hex_count": int(prg_hex_counts.get(rec.teryt_code, 0)),
                "building_count": int(prg_bldg_counts.get(rec.teryt_code, 0)),
                "population_est": round(float(prg_pop_sums.get(rec.teryt_code, 0.0)), 2),
                "geom_wkb": wkb.dumps(rec.geometry),
                "geom_wkt": wkt.dumps(rec.geometry),
            }
            for rec in prg_list
        ]
        prg_path = output_dir / f"{self.aoi_id}_prg.parquet"
        pq.write_table(
            pa.Table.from_pylist(prg_rows, schema=PRG_AREAS_SCHEMA),
            prg_path,
            compression="zstd",
        )

        return {
            "hexes_path": hexes_path,
            "hex_edges_path": hex_edges_path,
            "prg_path": prg_path,
            "hex_count": len(hex_rows),
            "hex_edge_count": len(hex_edge_rows),
            "prg_count": len(prg_rows),
        }


def _sample_worldpop_for_cells(raster_path: Path, cells: list[str]) -> dict[str, float]:
    """Assign each valid WorldPop raster pixel center to its single exact H3 cell (no bbox double-count)."""
    import numpy as np
    from pyproj import Transformer

    target_set = set(cells)
    if not target_set:
        return {}
    resolution = h3.get_resolution(cells[0])
    pop_by_cell: dict[str, float] = defaultdict(float)
    with rasterio.open(raster_path) as src:
        band = src.read(1)
        mask = np.isfinite(band) & (band > 0)
        if src.nodata is not None and np.isfinite(src.nodata):
            mask &= ~np.isclose(band, np.asarray(src.nodata, dtype=band.dtype), rtol=0.0, atol=1e-6)
        rows, cols = np.nonzero(mask)
        if rows.size == 0:
            return {hid: 0.0 for hid in cells}
        transform = src.transform
        lons, lats = transform @ (cols + 0.5, rows + 0.5)
        if src.crs is not None and src.crs.to_epsg() != 4326:
            transformer = Transformer.from_crs(src.crs, "EPSG:4326", always_xy=True)
            lons, lats = transformer.transform(lons, lats)
        vals = band[rows, cols]
        for lon, lat, fval in zip(lons.tolist(), lats.tolist(), vals.tolist()):
            hid = h3.latlng_to_cell(lat, lon, resolution)
            if hid in target_set:
                pop_by_cell[hid] += float(fval)
    return {hid: float(pop_by_cell.get(hid, 0.0)) for hid in cells}
