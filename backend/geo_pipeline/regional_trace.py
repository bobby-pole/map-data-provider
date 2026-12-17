"""SQLite graph index builder and fast BFS line-tracing for regional infrastructure."""

from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
from collections import deque
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
from shapely import wkb

TRACE_INDEX_SCHEMA_VERSION = "regional_trace_sqlite/v2"
GRID_SCALE = 250  # ~250-440 m grid cells at Polish latitudes
ENDPOINT_SNAP_DEG = 0.004  # ~350 m snap radius to match large substation/plant centroids
EDGE_CONTINUATION_DEG = 0.0005  # ~45 m max gap across split OSM ways / portals
EXACT_MATCH_DEG = 0.00002  # ~2 m exact vertex match

TERMINAL_NODE_TYPES = frozenset(
    {
        "substation",
        "plant",
        "water_works",
        "wastewater_plant",
        "desalination_plant",
        "gas_station",
        "gasometer",
        "heat_exchanger",
        "heating_station",
    }
)

_NODE_TYPE_PRIORITY: dict[str, int] = {
    "plant": 0,
    "substation": 1,
    "water_works": 1,
    "wastewater_plant": 1,
    "gas_station": 1,
    "gasometer": 1,
    "heating_station": 1,
    "heat_exchanger": 2,
    "transformer": 3,
    "generator": 4,
    "switch": 5,
}


def _grid_cell(lon: float, lat: float) -> tuple[int, int]:
    return int(math.floor(lon * GRID_SCALE)), int(math.floor(lat * GRID_SCALE))


def _dist_sq(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    return (lon1 - lon2) ** 2 + (lat1 - lat2) ** 2


def _extract_edge_identity(
    src_id: str,
    dst_id: str,
    row_idx: int,
    props: dict[str, Any] | None = None,
) -> tuple[str, str]:
    if props:
        raw_edge_id = props.get("edge_id")
        if isinstance(raw_edge_id, str) and raw_edge_id:
            return raw_edge_id, raw_edge_id.rsplit(":", 1)[-1]
    for candidate in (src_id, dst_id):
        if candidate.endswith(":start"):
            edge_id = candidate[:-6]
            return edge_id, edge_id.rsplit(":", 1)[-1]
        if candidate.endswith(":end"):
            edge_id = candidate[:-4]
            return edge_id, edge_id.rsplit(":", 1)[-1]
    fallback = f"edge:row:{row_idx}"
    return fallback, str(row_idx)


def _compatible_line(
    base_voltage: str | None,
    base_name: str | None,
    cand_voltage: str | None,
    cand_name: str | None,
    *,
    is_exact: bool,
) -> bool:
    if base_voltage and cand_voltage and base_voltage != cand_voltage:
        return False
    if is_exact:
        return True
    if base_name and cand_name:
        return base_name == cand_name
    return bool(base_voltage and cand_voltage and base_voltage == cand_voltage)


def is_trace_index_valid(
    sqlite_path: Path,
    *,
    nodes_sha256: str = "",
    edges_sha256: str = "",
) -> bool:
    """Return True when `sqlite_path` exists and matches expected Parquet SHA-256 digests."""

    if not sqlite_path.exists():
        return False
    try:
        conn = sqlite3.connect(f"file:{sqlite_path}?mode=ro", uri=True)
    except sqlite3.Error:
        return False
    try:
        rows = dict(conn.execute("SELECT key, value FROM meta").fetchall())
    except sqlite3.Error:
        return False
    finally:
        conn.close()
    return (
        rows.get("schema_version") == TRACE_INDEX_SCHEMA_VERSION
        and rows.get("nodes_sha256", "") == nodes_sha256
        and rows.get("edges_sha256", "") == edges_sha256
    )


def build_trace_index(
    *,
    nodes_parquet: Path,
    edges_parquet: Path,
    sqlite_path: Path,
    nodes_sha256: str = "",
    edges_sha256: str = "",
    batch_size: int = 25_000,
) -> Path:
    """Build an indexed SQLite graph database from `{region}_nodes.parquet` and `{region}_edges.parquet`."""

    sqlite_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = sqlite_path.with_name(f"{sqlite_path.name}.part.{os.getpid()}")
    tmp_path.unlink(missing_ok=True)

    conn = sqlite3.connect(str(tmp_path))
    try:
        conn.executescript(
            """
            PRAGMA journal_mode = OFF;
            PRAGMA synchronous = OFF;
            PRAGMA temp_store = MEMORY;
            CREATE TABLE meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE nodes (
                id TEXT PRIMARY KEY,
                domain TEXT NOT NULL,
                node_type TEXT NOT NULL,
                name TEXT,
                lon REAL NOT NULL,
                lat REAL NOT NULL,
                voltage TEXT,
                operator TEXT,
                osm_id TEXT NOT NULL,
                grid_x INTEGER NOT NULL,
                grid_y INTEGER NOT NULL
            );
            CREATE TABLE edges (
                edge_id TEXT PRIMARY KEY,
                osm_id TEXT NOT NULL,
                domain TEXT NOT NULL,
                relation TEXT NOT NULL,
                name TEXT,
                voltage TEXT,
                operator TEXT,
                start_lon REAL NOT NULL,
                start_lat REAL NOT NULL,
                end_lon REAL NOT NULL,
                end_lat REAL NOT NULL,
                start_gx INTEGER NOT NULL,
                start_gy INTEGER NOT NULL,
                end_gx INTEGER NOT NULL,
                end_gy INTEGER NOT NULL,
                geom_geojson TEXT NOT NULL
            );
            """
        )

        nodes_pf = pq.ParquetFile(nodes_parquet)
        node_cols = [
            "id",
            "domain",
            "node_type",
            "name",
            "lon",
            "lat",
            "voltage",
            "operator",
            "osm_id",
        ]
        for batch in nodes_pf.iter_batches(batch_size=batch_size, columns=node_cols):
            rows = batch.to_pylist()
            conn.executemany(
                """
                INSERT OR REPLACE INTO nodes (
                    id, domain, node_type, name, lon, lat, voltage, operator, osm_id, grid_x, grid_y
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        r["id"],
                        r["domain"],
                        r["node_type"],
                        r["name"],
                        float(r["lon"]),
                        float(r["lat"]),
                        r["voltage"],
                        r["operator"],
                        str(r["osm_id"] or ""),
                        *_grid_cell(float(r["lon"]), float(r["lat"])),
                    )
                    for r in rows
                ],
            )

        edges_pf = pq.ParquetFile(edges_parquet)
        edge_cols = ["src_id", "dst_id", "relation", "domain", "geom_wkb", "props"]
        row_idx = 0
        for batch in edges_pf.iter_batches(batch_size=batch_size, columns=edge_cols):
            rows = batch.to_pylist()
            edge_records: list[tuple[Any, ...]] = []
            for r in rows:
                if r["relation"] in {"feeds", "feeds_mv", "backup_power"}:
                    continue
                row_idx += 1
                geom = wkb.loads(r["geom_wkb"])
                coords = list(geom.coords)
                if len(coords) < 2:
                    continue
                start_lon, start_lat = float(coords[0][0]), float(coords[0][1])
                end_lon, end_lat = float(coords[-1][0]), float(coords[-1][1])
                start_gx, start_gy = _grid_cell(start_lon, start_lat)
                end_gx, end_gy = _grid_cell(end_lon, end_lat)
                props = json.loads(r["props"]) if r.get("props") else {}
                edge_id, osm_id = _extract_edge_identity(r["src_id"], r["dst_id"], row_idx, props)
                geom_json = json.dumps(
                    {
                        "type": "LineString",
                        "coordinates": [
                            [round(float(x), 6), round(float(y), 6)] for x, y in coords
                        ],
                    },
                    separators=(",", ":"),
                )
                edge_records.append(
                    (
                        edge_id,
                        osm_id,
                        r["domain"],
                        r["relation"],
                        str(props["name"]) if props.get("name") is not None else None,
                        str(props["voltage"]) if props.get("voltage") is not None else None,
                        str(props["operator"]) if props.get("operator") is not None else None,
                        start_lon,
                        start_lat,
                        end_lon,
                        end_lat,
                        start_gx,
                        start_gy,
                        end_gx,
                        end_gy,
                        geom_json,
                    )
                )
            conn.executemany(
                """
                INSERT OR REPLACE INTO edges (
                    edge_id, osm_id, domain, relation, name, voltage, operator,
                    start_lon, start_lat, end_lon, end_lat,
                    start_gx, start_gy, end_gx, end_gy, geom_geojson
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                edge_records,
            )

        conn.executescript(
            """
            CREATE INDEX idx_nodes_grid ON nodes(domain, grid_x, grid_y);
            CREATE INDEX idx_edges_osm ON edges(osm_id);
            CREATE INDEX idx_edges_start ON edges(domain, start_gx, start_gy);
            CREATE INDEX idx_edges_end ON edges(domain, end_gx, end_gy);
            """
        )
        conn.executemany(
            "INSERT INTO meta (key, value) VALUES (?, ?)",
            [
                ("schema_version", TRACE_INDEX_SCHEMA_VERSION),
                ("nodes_sha256", nodes_sha256),
                ("edges_sha256", edges_sha256),
            ],
        )
        conn.commit()
    except Exception:
        conn.close()
        tmp_path.unlink(missing_ok=True)
        raise
    conn.close()
    tmp_path.replace(sqlite_path)
    return sqlite_path


def _find_nearby_nodes(
    conn: sqlite3.Connection,
    domain: str,
    lon: float,
    lat: float,
) -> list[dict[str, Any]]:
    gx, gy = _grid_cell(lon, lat)
    rows = conn.execute(
        """
        SELECT id, domain, node_type, name, lon, lat, voltage, operator, osm_id
        FROM nodes
        WHERE domain = ? AND grid_x BETWEEN ? AND ? AND grid_y BETWEEN ? AND ?
        """,
        (domain, gx - 1, gx + 1, gy - 1, gy + 1),
    ).fetchall()

    max_dist_sq = ENDPOINT_SNAP_DEG**2
    matched: list[tuple[int, float, dict[str, Any]]] = []
    for row in rows:
        n_lon, n_lat = float(row[4]), float(row[5])
        dist_sq = _dist_sq(lon, lat, n_lon, n_lat)
        if dist_sq <= max_dist_sq:
            node_type = str(row[2])
            priority = _NODE_TYPE_PRIORITY.get(node_type, 10)
            matched.append(
                (
                    priority,
                    dist_sq,
                    {
                        "id": row[0],
                        "domain": row[1],
                        "node_type": node_type,
                        "name": row[3],
                        "lon": n_lon,
                        "lat": n_lat,
                        "voltage": row[6],
                        "operator": row[7],
                        "osm_id": row[8],
                    },
                )
            )
    matched.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in matched]


def trace_regional_feature(
    sqlite_path: Path,
    feature_id: str,
    *,
    region_id: str = "",
    max_segments: int = 80,
    max_depth: int = 40,
) -> dict[str, Any] | None:
    """Trace connected line segments and terminal nodes around `feature_id`."""

    conn = sqlite3.connect(f"file:{sqlite_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        seed = conn.execute(
            "SELECT * FROM edges WHERE edge_id = ? OR osm_id = ? LIMIT 1",
            (feature_id, feature_id),
        ).fetchone()
        if seed is None:
            return None

        domain = str(seed["domain"])
        base_voltage = seed["voltage"]
        base_name = seed["name"]

        visited_edges: dict[str, sqlite3.Row] = {str(seed["edge_id"]): seed}
        connected_nodes: dict[str, dict[str, Any]] = {}
        queue: deque[tuple[float, float, int]] = deque(
            [
                (float(seed["start_lon"]), float(seed["start_lat"]), 0),
                (float(seed["end_lon"]), float(seed["end_lat"]), 0),
            ]
        )

        exact_sq = EXACT_MATCH_DEG**2
        cont_sq = EDGE_CONTINUATION_DEG**2

        while queue and len(visited_edges) < max_segments:
            lon, lat, depth = queue.popleft()
            nearby_nodes = _find_nearby_nodes(conn, domain, lon, lat)
            has_terminal = False
            for node in nearby_nodes:
                connected_nodes.setdefault(node["id"], node)
                if node["node_type"] in TERMINAL_NODE_TYPES:
                    has_terminal = True
            if has_terminal or depth >= max_depth:
                continue

            gx, gy = _grid_cell(lon, lat)
            candidates = conn.execute(
                """
                SELECT * FROM edges
                WHERE domain = ?
                  AND (
                    (start_gx BETWEEN ? AND ? AND start_gy BETWEEN ? AND ?)
                    OR (end_gx BETWEEN ? AND ? AND end_gy BETWEEN ? AND ?)
                  )
                """,
                (domain, gx - 1, gx + 1, gy - 1, gy + 1, gx - 1, gx + 1, gy - 1, gy + 1),
            ).fetchall()

            for cand in candidates:
                cand_id = str(cand["edge_id"])
                if cand_id in visited_edges:
                    continue
                s_lon, s_lat = float(cand["start_lon"]), float(cand["start_lat"])
                e_lon, e_lat = float(cand["end_lon"]), float(cand["end_lat"])
                d_start = _dist_sq(lon, lat, s_lon, s_lat)
                d_end = _dist_sq(lon, lat, e_lon, e_lat)
                best_d = min(d_start, d_end)
                if best_d > cont_sq:
                    continue
                if not _compatible_line(
                    base_voltage,
                    base_name,
                    cand["voltage"],
                    cand["name"],
                    is_exact=(best_d <= exact_sq),
                ):
                    continue
                visited_edges[cand_id] = cand
                if d_start <= d_end:
                    queue.append((e_lon, e_lat, depth + 1))
                else:
                    queue.append((s_lon, s_lat, depth + 1))
                if len(visited_edges) >= max_segments:
                    break

        # Also resolve nodes at the outer tips of all visited segments if queue exhausted early
        segments = [
            {
                "id": str(row["edge_id"]),
                "osm_id": str(row["osm_id"]),
                "name": row["name"],
                "voltage": row["voltage"],
                "operator": row["operator"],
                "geometry": json.loads(row["geom_geojson"]),
            }
            for row in visited_edges.values()
        ]
        nodes_list = sorted(
            connected_nodes.values(),
            key=lambda n: (_NODE_TYPE_PRIORITY.get(n["node_type"], 10), str(n.get("name") or "")),
        )
        return {
            "region_id": region_id,
            "feature_id": str(seed["edge_id"]),
            "domain": domain,
            "segments": segments,
            "connected_nodes": nodes_list,
            "endpoints": {
                "start": [float(seed["start_lon"]), float(seed["start_lat"])],
                "end": [float(seed["end_lon"]), float(seed["end_lat"])],
            },
        }
    finally:
        conn.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build or query regional SQLite line-trace index.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    build_cmd = subparsers.add_parser("build", help="Build SQLite trace index from Parquet files.")
    build_cmd.add_argument("--nodes", required=True, type=Path)
    build_cmd.add_argument("--edges", required=True, type=Path)
    build_cmd.add_argument("--sqlite", required=True, type=Path)
    build_cmd.add_argument("--nodes-sha256", default="")
    build_cmd.add_argument("--edges-sha256", default="")

    trace_cmd = subparsers.add_parser(
        "trace", help="Trace a feature from an existing SQLite index."
    )
    trace_cmd.add_argument("--sqlite", required=True, type=Path)
    trace_cmd.add_argument("--feature-id", required=True)
    trace_cmd.add_argument("--region-id", default="")

    args = parser.parse_args(argv)
    if args.command == "build":
        out = build_trace_index(
            nodes_parquet=args.nodes,
            edges_parquet=args.edges,
            sqlite_path=args.sqlite,
            nodes_sha256=args.nodes_sha256,
            edges_sha256=args.edges_sha256,
        )
        print(json.dumps({"sqlite_path": str(out), "size_bytes": out.stat().st_size}))
        return 0

    result = trace_regional_feature(args.sqlite, args.feature_id, region_id=args.region_id)
    if result is None:
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
