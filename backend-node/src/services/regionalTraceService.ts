import { execFile } from "node:child_process";
import { mkdir } from "node:fs/promises";
import path from "node:path";
import { DatabaseSync } from "node:sqlite";
import { promisify } from "node:util";

import type { RegionalManifest, RegionalTraceResponse } from "../types/regions.js";
import { notFound, ProviderDataError } from "./providerPaths.js";
import { runtimePythonExecutable } from "./runtimePython.js";

const execFileAsync = promisify(execFile);

const TRACE_INDEX_SCHEMA_VERSION = "regional_trace_sqlite/v2";
const GRID_SCALE = 250;
const ENDPOINT_SNAP_DEG = 0.004;
const EDGE_CONTINUATION_DEG = 0.0005;
const EXACT_MATCH_DEG = 0.00002;
const TERMINAL_NODE_TYPES = new Set([
  "substation",
  "plant",
  "water_works",
  "wastewater_plant",
  "desalination_plant",
  "gas_station",
  "gasometer",
  "heat_exchanger",
  "heating_station",
]);
const NODE_TYPE_PRIORITY: Record<string, number> = {
  plant: 0,
  substation: 1,
  water_works: 1,
  wastewater_plant: 1,
  gas_station: 1,
  gasometer: 1,
  heating_station: 1,
  heat_exchanger: 2,
  transformer: 3,
  generator: 4,
  switch: 5,
};

const inFlightIndexBuilds = new Map<string, Promise<string>>();

type EdgeRow = {
  edge_id: string;
  osm_id: string;
  domain: string;
  relation: string;
  name: string | null;
  voltage: string | null;
  operator: string | null;
  start_lon: number;
  start_lat: number;
  end_lon: number;
  end_lat: number;
  geom_geojson: string;
};

type NodeRow = {
  id: string;
  domain: string;
  node_type: string;
  name: string | null;
  lon: number;
  lat: number;
  voltage: string | null;
  operator: string | null;
  osm_id: string;
};

function gridCell(lon: number, lat: number): [number, number] {
  return [Math.floor(lon * GRID_SCALE), Math.floor(lat * GRID_SCALE)];
}

function distSq(lon1: number, lat1: number, lon2: number, lat2: number): number {
  return (lon1 - lon2) ** 2 + (lat1 - lat2) ** 2;
}

function compatibleLine(
  baseVoltage: string | null,
  baseName: string | null,
  candVoltage: string | null,
  candName: string | null,
  isExact: boolean,
): boolean {
  if (baseVoltage && candVoltage && baseVoltage !== candVoltage) {
    return false;
  }
  if (isExact) {
    return true;
  }
  if (baseName && candName) {
    return baseName === candName;
  }
  return Boolean(baseVoltage && candVoltage && baseVoltage === candVoltage);
}

function isIndexValid(sqlitePath: string, manifest: RegionalManifest): boolean {
  try {
    const db = new DatabaseSync(sqlitePath, { readOnly: true });
    try {
      const rows = db.prepare("SELECT key, value FROM meta").all() as Array<{
        key: string;
        value: string;
      }>;
      const meta = new Map(rows.map((r) => [r.key, r.value]));
      return (
        meta.get("schema_version") === TRACE_INDEX_SCHEMA_VERSION &&
        meta.get("nodes_sha256") === manifest.artifacts.nodes.sha256 &&
        meta.get("edges_sha256") === manifest.artifacts.edges.sha256
      );
    } finally {
      db.close();
    }
  } catch {
    return false;
  }
}

export async function ensureRegionTraceIndex(
  regionId: string,
  manifest: RegionalManifest,
  regionRoot: string,
  runtimeRoot: string,
  projectRoot: string,
): Promise<string> {
  const traceDir = path.join(runtimeRoot, "regions");
  const sqlitePath = path.join(traceDir, `${regionId}_trace.sqlite`);
  if (isIndexValid(sqlitePath, manifest)) {
    return sqlitePath;
  }

  const existingBuild = inFlightIndexBuilds.get(sqlitePath);
  if (existingBuild) {
    return existingBuild;
  }

  const buildPromise = (async () => {
    try {
      await mkdir(traceDir, { recursive: true });
      const backendDir = process.env.MDQ_BACKEND_DIR ?? path.join(projectRoot, "backend");
      const pythonBin = runtimePythonExecutable(backendDir);
      const nodesPath = path.join(regionRoot, manifest.artifacts.nodes.path);
      const edgesPath = path.join(regionRoot, manifest.artifacts.edges.path);
      await execFileAsync(
        pythonBin,
        [
          "-m",
          "geo_pipeline.regional_trace",
          "build",
          "--nodes",
          nodesPath,
          "--edges",
          edgesPath,
          "--sqlite",
          sqlitePath,
          "--nodes-sha256",
          manifest.artifacts.nodes.sha256,
          "--edges-sha256",
          manifest.artifacts.edges.sha256,
        ],
        {
          cwd: backendDir,
          env: { ...process.env, PYTHONPATH: backendDir },
          timeout: 120_000,
        },
      );
      return sqlitePath;
    } catch (error) {
      const detail = error instanceof Error ? error.message : String(error);
      console.error(`[regionalTrace] Failed to build trace index for '${regionId}':`, detail);
      throw new ProviderDataError(
        "worker_failed",
        `Failed to build regional trace index for '${regionId}': ${detail}`,
      );
    }
  })().finally(() => {
    inFlightIndexBuilds.delete(sqlitePath);
  });

  inFlightIndexBuilds.set(sqlitePath, buildPromise);
  return buildPromise;
}

function findNearbyNodes(db: DatabaseSync, domain: string, lon: number, lat: number): NodeRow[] {
  const [gx, gy] = gridCell(lon, lat);
  const rows = db
    .prepare(
      `SELECT id, domain, node_type, name, lon, lat, voltage, operator, osm_id
       FROM nodes
       WHERE domain = ? AND grid_x BETWEEN ? AND ? AND grid_y BETWEEN ? AND ?`,
    )
    .all(domain, gx - 1, gx + 1, gy - 1, gy + 1) as NodeRow[];

  const maxDistSq = ENDPOINT_SNAP_DEG ** 2;
  const matched: Array<{ priority: number; dist: number; row: NodeRow }> = [];
  for (const row of rows) {
    const dist = distSq(lon, lat, row.lon, row.lat);
    if (dist <= maxDistSq) {
      matched.push({
        priority: NODE_TYPE_PRIORITY[row.node_type] ?? 10,
        dist,
        row,
      });
    }
  }
  matched.sort((a, b) => a.priority - b.priority || a.dist - b.dist);
  return matched.map((m) => m.row);
}

export function queryRegionalTrace(
  sqlitePath: string,
  regionId: string,
  featureId: string,
  maxSegments = 80,
  maxDepth = 40,
): RegionalTraceResponse {
  if (!/^[a-zA-Z0-9:_-]+$/.test(featureId)) {
    throw new ProviderDataError("invalid_request", "featureId contains invalid characters.");
  }

  const db = new DatabaseSync(sqlitePath, { readOnly: true });
  try {
    const seed = db
      .prepare("SELECT * FROM edges WHERE edge_id = ? OR osm_id = ? LIMIT 1")
      .get(featureId, featureId) as EdgeRow | undefined;

    if (!seed) {
      throw notFound(`Regional edge '${featureId}' was not found in '${regionId}'.`);
    }

    const visited = new Map<string, EdgeRow>([[seed.edge_id, seed]]);
    const connectedNodes = new Map<string, NodeRow>();
    const queue: Array<{ lon: number; lat: number; depth: number }> = [
      { lon: seed.start_lon, lat: seed.start_lat, depth: 0 },
      { lon: seed.end_lon, lat: seed.end_lat, depth: 0 },
    ];

    const exactSq = EXACT_MATCH_DEG ** 2;
    const contSq = EDGE_CONTINUATION_DEG ** 2;
    const candStmt = db.prepare(
      `SELECT * FROM edges
       WHERE domain = ?
         AND (
           (start_gx BETWEEN ? AND ? AND start_gy BETWEEN ? AND ?)
           OR (end_gx BETWEEN ? AND ? AND end_gy BETWEEN ? AND ?)
         )`,
    );

    while (queue.length > 0 && visited.size < maxSegments) {
      const current = queue.shift()!;
      const nearby = findNearbyNodes(db, seed.domain, current.lon, current.lat);
      let hasTerminal = false;
      for (const node of nearby) {
        if (!connectedNodes.has(node.id)) {
          connectedNodes.set(node.id, node);
        }
        if (TERMINAL_NODE_TYPES.has(node.node_type)) {
          hasTerminal = true;
        }
      }
      if (hasTerminal || current.depth >= maxDepth) {
        continue;
      }

      const [gx, gy] = gridCell(current.lon, current.lat);
      const candidates = candStmt.all(
        seed.domain,
        gx - 1,
        gx + 1,
        gy - 1,
        gy + 1,
        gx - 1,
        gx + 1,
        gy - 1,
        gy + 1,
      ) as EdgeRow[];

      for (const cand of candidates) {
        if (visited.has(cand.edge_id)) {
          continue;
        }
        const dStart = distSq(current.lon, current.lat, cand.start_lon, cand.start_lat);
        const dEnd = distSq(current.lon, current.lat, cand.end_lon, cand.end_lat);
        const bestD = Math.min(dStart, dEnd);
        if (bestD > contSq) {
          continue;
        }
        if (!compatibleLine(seed.voltage, seed.name, cand.voltage, cand.name, bestD <= exactSq)) {
          continue;
        }
        visited.set(cand.edge_id, cand);
        if (dStart <= dEnd) {
          queue.push({ lon: cand.end_lon, lat: cand.end_lat, depth: current.depth + 1 });
        } else {
          queue.push({ lon: cand.start_lon, lat: cand.start_lat, depth: current.depth + 1 });
        }
        if (visited.size >= maxSegments) {
          break;
        }
      }
    }

    const segments = [...visited.values()].map((row) => ({
      id: row.edge_id,
      osm_id: row.osm_id,
      name: row.name,
      voltage: row.voltage,
      operator: row.operator,
      geometry: JSON.parse(row.geom_geojson) as {
        type: "LineString";
        coordinates: Array<[number, number]>;
      },
    }));

    const nodesList = [...connectedNodes.values()].sort(
      (a, b) =>
        (NODE_TYPE_PRIORITY[a.node_type] ?? 10) - (NODE_TYPE_PRIORITY[b.node_type] ?? 10) ||
        (a.name ?? "").localeCompare(b.name ?? ""),
    );

    return {
      region_id: regionId,
      feature_id: seed.edge_id,
      domain: seed.domain,
      segments,
      connected_nodes: nodesList,
      endpoints: {
        start: [seed.start_lon, seed.start_lat],
        end: [seed.end_lon, seed.end_lat],
      },
    };
  } finally {
    db.close();
  }
}
