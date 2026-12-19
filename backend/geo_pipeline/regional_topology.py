"""Spatial endpoint snapping and line-network topology derivation for regional ETL."""

from __future__ import annotations

import json
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Any

import pyproj
from shapely import wkb, wkt
from shapely.geometry import LineString, Point
from shapely.geometry.base import BaseGeometry
from shapely.ops import transform
from shapely.strtree import STRtree

from geo_pipeline.regional_pbf import (
    OSM_SOURCE_CONFIDENCE,
    OSM_SOURCE_NAME,
    parse_voltage_volts,
)

_TO_2180 = pyproj.Transformer.from_crs("EPSG:4326", "EPSG:2180", always_xy=True).transform
DEFAULT_SNAP_DISTANCE_M = 150.0
JUNCTION_GRID_M = 25.0
HV_THRESHOLD_VOLTS = 110_000


@dataclass(frozen=True)
class IndexedNode:
    stable_id: str
    domain: str
    node_type: str
    voltage_volts: int | None
    is_transmission: bool
    geom_2180: BaseGeometry
    rep_lon: float
    rep_lat: float


class SpatialNodeSnapper:
    """Projects domain nodes (points and polygons) into EPSG:2180 for buffered endpoint snapping."""

    def __init__(self, *, snap_distance_m: float = DEFAULT_SNAP_DISTANCE_M) -> None:
        self.snap_distance_m = snap_distance_m
        self._nodes_by_domain: dict[str, list[IndexedNode]] = defaultdict(list)
        self._nodes_by_id: dict[str, IndexedNode] = {}
        self._trees_by_domain: dict[str, STRtree] = {}
        self._junction_buckets: dict[tuple[str, int, int], list[tuple[float, float, str]]] = (
            defaultdict(list)
        )
        self._junction_seq = 0
        self._finalized = False

    def add_node(
        self,
        *,
        domain: str,
        stable_id: str,
        node_type: str,
        tags: dict[str, Any],
        geom_4326: BaseGeometry,
        rep_lon: float,
        rep_lat: float,
    ) -> None:
        geom_2180 = transform(_TO_2180, geom_4326)
        volts = parse_voltage_volts(tags.get("voltage"))
        is_transmission = tags.get("substation") == "transmission"
        entry = IndexedNode(
            stable_id=stable_id,
            domain=domain,
            node_type=node_type,
            voltage_volts=volts,
            is_transmission=is_transmission,
            geom_2180=geom_2180,
            rep_lon=rep_lon,
            rep_lat=rep_lat,
        )
        self._nodes_by_domain[domain].append(entry)
        self._nodes_by_id[stable_id] = entry
        self._finalized = False

    def finalize(self) -> None:
        self._trees_by_domain = {
            domain: STRtree([n.geom_2180 for n in nodes])
            for domain, nodes in self._nodes_by_domain.items()
            if nodes
        }
        self._finalized = True

    def get_node(self, stable_id: str) -> IndexedNode | None:
        return self._nodes_by_id.get(stable_id)

    def all_domain_nodes(self, domain: str) -> list[IndexedNode]:
        return self._nodes_by_domain.get(domain, [])

    def snap_endpoint(self, domain: str, lon: float, lat: float) -> str | None:
        if not self._finalized:
            self.finalize()
        tree = self._trees_by_domain.get(domain)
        nodes = self._nodes_by_domain.get(domain)
        if tree is None or not nodes:
            return None

        pt_2180 = transform(_TO_2180, Point(lon, lat))
        candidate_indices = tree.query(pt_2180.buffer(self.snap_distance_m))
        best_id: str | None = None
        best_dist = self.snap_distance_m + 1e-6
        for idx in candidate_indices:
            node = nodes[int(idx)]
            dist = float(node.geom_2180.distance(pt_2180))
            if dist <= self.snap_distance_m and (
                dist < best_dist
                or (dist == best_dist and (best_id is None or node.stable_id < best_id))
            ):
                best_dist = dist
                best_id = node.stable_id
        return best_id

    def junction_id(self, domain: str, lon: float, lat: float) -> str:
        x, y = _TO_2180(lon, lat)
        gx = int(x // JUNCTION_GRID_M)
        gy = int(y // JUNCTION_GRID_M)
        max_sq = JUNCTION_GRID_M * JUNCTION_GRID_M
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for cx, cy, jid in self._junction_buckets.get((domain, gx + dx, gy + dy), ()):
                    if (x - cx) ** 2 + (y - cy) ** 2 <= max_sq:
                        return jid
        self._junction_seq += 1
        jid = f"junc:{domain}:{self._junction_seq}"
        self._junction_buckets[(domain, gx, gy)].append((x, y, jid))
        return jid


def derive_power_topology_edges(
    *,
    snapper: SpatialNodeSnapper,
    power_segments: list[tuple[str, str, int | None]],
    max_hops: int = 12,
    max_backup_roots: int = 2,
) -> list[dict[str, Any]]:
    """Derive `feeds`, `feeds_mv`, and bounded `backup_power` edges along stitched power segments."""
    if max_backup_roots < 0:
        raise ValueError(f"max_backup_roots must be >= 0, got {max_backup_roots}")

    adj_sets: dict[str, set[tuple[str, int | None]]] = defaultdict(set)
    for src_id, dst_id, volts in power_segments:
        if src_id == dst_id:
            continue
        adj_sets[src_id].add((dst_id, volts))
        adj_sets[dst_id].add((src_id, volts))

    power_nodes = snapper.all_domain_nodes("power")
    gpz_roots = sorted(
        [
            n.stable_id
            for n in power_nodes
            if n.node_type == "plant"
            or (
                n.node_type == "substation"
                and (
                    n.is_transmission
                    or (n.voltage_volts is not None and n.voltage_volts >= HV_THRESHOLD_VOLTS)
                )
            )
        ]
    )

    if not gpz_roots:
        return []

    # Multi-source BFS storing exact primary (hops, root_id) + bounded top-k secondary backups
    primary_root: dict[str, tuple[int, str]] = {}
    secondary_roots: dict[str, dict[str, int]] = defaultdict(dict)
    queue: deque[tuple[str, str, int]] = deque()
    for root_id in gpz_roots:
        primary_root[root_id] = (0, root_id)
        queue.append((root_id, root_id, 0))

    def _record_backup(node_id: str, cand_root: str, cand_hops: int) -> bool:
        if max_backup_roots == 0:
            return False
        sec = secondary_roots[node_id]
        prev_h = sec.get(cand_root)
        if prev_h is not None and cand_hops >= prev_h:
            return False
        sec[cand_root] = cand_hops
        if len(sec) > max_backup_roots:
            # Evict the worst (largest hops, then lexicographically largest root_id)
            worst_root = max(sec.items(), key=lambda item: (item[1], item[0]))[0]
            del sec[worst_root]
            return worst_root != cand_root
        return True

    visited_per_root: set[tuple[str, str]] = {(r, r) for r in gpz_roots}
    while queue:
        curr, root_id, hops = queue.popleft()
        if hops >= max_hops:
            continue
        for nxt, _ in adj_sets.get(curr, ()):
            state = (nxt, root_id)
            if state in visited_per_root:
                continue
            visited_per_root.add(state)
            next_hops = hops + 1
            existing = primary_root.get(nxt)
            should_enqueue = False
            if existing is None or (next_hops, root_id) < existing:
                if existing is not None and existing[1] != root_id:
                    _record_backup(nxt, existing[1], existing[0])
                primary_root[nxt] = (next_hops, root_id)
                should_enqueue = True
            elif existing[1] != root_id:
                should_enqueue = _record_backup(nxt, root_id, next_hops)
            if should_enqueue:
                queue.append((nxt, root_id, next_hops))

    derived_edges: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str, str]] = set()
    for node in power_nodes:
        nid = node.stable_id
        prim = primary_root.get(nid)
        if prim is None:
            continue
        _, root_id = prim
        if root_id != nid:
            root_node = snapper.get_node(root_id)
            if root_node is not None:
                is_hv = node.is_transmission or (
                    node.voltage_volts is not None and node.voltage_volts >= HV_THRESHOLD_VOLTS
                )
                relation = "feeds" if is_hv else "feeds_mv"
                key = (root_id, nid, relation)
                if key not in seen_pairs:
                    seen_pairs.add(key)
                    line = LineString(
                        [(root_node.rep_lon, root_node.rep_lat), (node.rep_lon, node.rep_lat)]
                    )
                    derived_edges.append(
                        {
                            "src_id": root_id,
                            "dst_id": nid,
                            "relation": relation,
                            "domain": "power",
                            "weight": float(line.length),
                            "geom_wkb": wkb.dumps(line),
                            "geom_wkt": wkt.dumps(line),
                            "source": OSM_SOURCE_NAME,
                            "source_confidence": OSM_SOURCE_CONFIDENCE,
                            "props": json.dumps(
                                {
                                    "evidence": "inferred_from_lines",
                                    "root_gpz_id": root_id,
                                },
                                ensure_ascii=False,
                            ),
                        }
                    )

        top_backups = sorted(
            secondary_roots.get(nid, {}).items(),
            key=lambda item: (item[1], item[0]),
        )[: max(0, max_backup_roots)]
        for backup_root_id, _ in top_backups:
            if backup_root_id == nid:
                continue
            b_node = snapper.get_node(backup_root_id)
            if b_node is None:
                continue
            key = (backup_root_id, nid, "backup_power")
            if key in seen_pairs:
                continue
            seen_pairs.add(key)
            line = LineString([(b_node.rep_lon, b_node.rep_lat), (node.rep_lon, node.rep_lat)])
            derived_edges.append(
                {
                    "src_id": backup_root_id,
                    "dst_id": nid,
                    "relation": "backup_power",
                    "domain": "power",
                    "weight": float(line.length),
                    "geom_wkb": wkb.dumps(line),
                    "geom_wkt": wkt.dumps(line),
                    "source": OSM_SOURCE_NAME,
                    "source_confidence": OSM_SOURCE_CONFIDENCE,
                    "props": json.dumps(
                        {
                            "evidence": "inferred_from_lines",
                            "root_gpz_id": backup_root_id,
                        },
                        ensure_ascii=False,
                    ),
                }
            )
    return derived_edges
