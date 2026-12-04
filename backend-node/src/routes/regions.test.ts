import { createHash } from "node:crypto";
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { DatabaseSync } from "node:sqlite";

import request from "supertest";
import { afterEach, describe, expect, it } from "vitest";

import { createApp } from "../app.js";
import {
  regionalListResponseSchema,
  regionalManifestSchema,
  regionalTraceResponseSchema,
} from "../types/regions.js";

const tempDirs: string[] = [];

async function writeRegionFixture(
  root: string,
  regionId: string,
  bbox: [number, number, number, number],
): Promise<void> {
  const regionDir = path.join(root, regionId);
  await mkdir(regionDir, { recursive: true });

  const pmtilesBytes = Buffer.from(`PMTiles\x03${regionId}-regional-test-archive-bytes`);
  const nodesBytes = Buffer.from(`PAR1mock-${regionId}-nodes-parquetPAR1`);
  const edgesBytes = Buffer.from(`PAR1mock-${regionId}-edges-parquetPAR1`);

  await writeFile(path.join(regionDir, `${regionId}_infra.pmtiles`), pmtilesBytes);
  await writeFile(path.join(regionDir, `${regionId}_nodes.parquet`), nodesBytes);
  await writeFile(path.join(regionDir, `${regionId}_edges.parquet`), edgesBytes);

  const sha = (buf: Buffer) => createHash("sha256").update(buf).digest("hex");

  const manifest = {
    schema_version: "regional_manifest/v1",
    pmtiles_schema: "regional_v1",
    region_id: regionId,
    version: "2026-11-30T12:00:00Z",
    generated_at: "2026-11-30T12:00:00Z",
    bbox,
    source_registry_id: "openstreetmap",
    source: "openstreetmap",
    source_confidence: "medium",
    attribution: "© OpenStreetMap contributors",
    license: "ODbL-1.0",
    artifacts: {
      pmtiles: {
        path: `${regionId}_infra.pmtiles`,
        url: `/api/regions/${regionId}/pmtiles`,
        sha256: sha(pmtilesBytes),
        size_bytes: pmtilesBytes.length,
      },
      nodes: {
        path: `${regionId}_nodes.parquet`,
        url: `/api/regions/${regionId}/artifacts/${regionId}_nodes.parquet`,
        sha256: sha(nodesBytes),
        size_bytes: nodesBytes.length,
        row_count: 10,
      },
      edges: {
        path: `${regionId}_edges.parquet`,
        url: `/api/regions/${regionId}/artifacts/${regionId}_edges.parquet`,
        sha256: sha(edgesBytes),
        size_bytes: edgesBytes.length,
        row_count: 5,
      },
    },
    pmtiles_layers: [
      {
        source_layer: "power_lines",
        domain: "power",
        geometry: "line",
        min_zoom: 5,
        max_zoom: 14,
        presentation_only: false,
        feature_count: 5,
      },
    ],
  };

  await writeFile(path.join(regionDir, "manifest.json"), JSON.stringify(manifest, null, 2));
}

async function createTempRegionsFixture(includePoland = false): Promise<string> {
  const root = await mkdtemp(path.join(os.tmpdir(), "mdq-regions-test-"));
  tempDirs.push(root);
  await writeRegionFixture(root, "slaskie", [18.03, 49.39, 19.97, 51.1]);
  if (includePoland) {
    await writeRegionFixture(root, "poland", [14.12, 49.0, 24.15, 54.84]);
  }
  return root;
}

afterEach(async () => {
  await Promise.all(tempDirs.splice(0).map((dir) => rm(dir, { recursive: true, force: true })));
});

describe("GET /api/regions", () => {
  it("lists available regional manifests and serves manifest JSON", async () => {
    const regionsRoot = await createTempRegionsFixture();
    const app = createApp({ regionDataPaths: { regionsRoot } });

    const listRes = await request(app).get("/api/regions");
    expect(listRes.status).toBe(200);
    expect(listRes.body.response_version).toBe("provider_region_list/v1");
    expect(listRes.body.regions).toHaveLength(1);
    expect(listRes.body.regions[0].region_id).toBe("slaskie");

    const manifestRes = await request(app).get("/api/regions/slaskie/manifest");
    expect(manifestRes.status).toBe(200);
    expect(manifestRes.body.schema_version).toBe("regional_manifest/v1");
    expect(manifestRes.body.pmtiles_schema).toBe("regional_v1");
    expect(manifestRes.body.source_registry_id).toBe("openstreetmap");
    expect(manifestRes.body.license).toBe("ODbL-1.0");
  });

  it("supports HEAD, HTTP Range 206, 304 ETag, 416, and CORS on /api/regions/:regionId/pmtiles", async () => {
    const regionsRoot = await createTempRegionsFixture();
    const app = createApp({ regionDataPaths: { regionsRoot } });

    const headRes = await request(app).head("/api/regions/slaskie/pmtiles");
    expect(headRes.status).toBe(200);
    expect(headRes.headers["accept-ranges"]).toBe("bytes");
    expect(headRes.headers["access-control-allow-origin"]).toBe("*");
    expect(Number(headRes.headers["content-length"])).toBeGreaterThan(0);

    const rangeRes = await request(app)
      .get("/api/regions/slaskie/pmtiles")
      .set("Range", "bytes=0-6");
    expect(rangeRes.status).toBe(206);
    expect(rangeRes.headers["accept-ranges"]).toBe("bytes");
    expect(rangeRes.headers["content-range"]).toMatch(/^bytes 0-6\/\d+$/);
    expect(rangeRes.headers["access-control-allow-origin"]).toBe("*");
    expect(rangeRes.text).toBe("PMTiles");

    const notModifiedRes = await request(app)
      .get("/api/regions/slaskie/pmtiles")
      .set("If-None-Match", rangeRes.headers.etag ?? "");
    expect(notModifiedRes.status).toBe(304);

    const badRangeRes = await request(app).get("/api/regions/slaskie/pmtiles");
    expect(badRangeRes.status).toBe(416);
  });

  it("exempts GET and HEAD /api/regions/:regionId/pmtiles from rate limiting", async () => {
    const regionsRoot = await createTempRegionsFixture();
    const app = createApp({
      regionDataPaths: { regionsRoot },
      rateLimitOptions: { windowMs: 60_000, maxRequests: 2 },
    });

    for (let i = 0; i < 5; i += 1) {
      const headRes = await request(app).head("/api/regions/slaskie/pmtiles");
      expect(headRes.status).toBe(200);
      const tileRes = await request(app)
        .get("/api/regions/slaskie/pmtiles")
        .set("Range", "bytes=0-3");
      expect(tileRes.status).toBe(206);
    }

    // Normal API routes are still rate-limited after 2 requests
    expect((await request(app).get("/api/regions")).status).toBe(200);
    expect((await request(app).get("/api/regions")).status).toBe(200);
    expect((await request(app).get("/api/regions")).status).toBe(429);
  });

  it("serves parquet artifacts and blocks path-traversal attempts", async () => {
    const regionsRoot = await createTempRegionsFixture();
    const app = createApp({ regionDataPaths: { regionsRoot } });

    const nodesRes = await request(app).get("/api/regions/slaskie/artifacts/slaskie_nodes.parquet");
    expect(nodesRes.status).toBe(200);
    expect(nodesRes.headers["content-type"]).toContain("application/vnd.apache.parquet");

    const traversalRes = await request(app).get(
      "/api/regions/slaskie/artifacts/..%2F..%2Fpackage.json",
    );
    expect(traversalRes.status).toBe(422);

    const unknownRes = await request(app).get("/api/regions/slaskie/artifacts/secret.parquet");
    expect(unknownRes.status).toBe(404);
  });

  it("lists and serves poland region manifest, HTTP Range 206 PMTiles, and parquet artifacts alongside slaskie", async () => {
    const regionsRoot = await createTempRegionsFixture(true);
    const app = createApp({ regionDataPaths: { regionsRoot } });

    const listRes = await request(app).get("/api/regions");
    expect(listRes.status).toBe(200);
    const listBody = regionalListResponseSchema.parse(listRes.body);
    expect(listBody.regions.map((r) => r.region_id)).toEqual(["poland", "slaskie"]);

    const manifestRes = await request(app).get("/api/regions/poland/manifest");
    expect(manifestRes.status).toBe(200);
    const manifestBody = regionalManifestSchema.parse(manifestRes.body);
    expect(manifestBody.schema_version).toBe("regional_manifest/v1");
    expect(manifestBody.region_id).toBe("poland");
    expect(manifestBody.bbox).toEqual([14.12, 49.0, 24.15, 54.84]);
    expect(manifestBody.artifacts.nodes.url).toBe(
      "/api/regions/poland/artifacts/poland_nodes.parquet",
    );
    expect(manifestBody.artifacts.edges.url).toBe(
      "/api/regions/poland/artifacts/poland_edges.parquet",
    );

    const headRes = await request(app).head("/api/regions/poland/pmtiles");
    expect(headRes.status).toBe(200);
    expect(headRes.headers["accept-ranges"]).toBe("bytes");
    expect(headRes.headers.etag).toBeTruthy();

    const rangeRes = await request(app)
      .get("/api/regions/poland/pmtiles")
      .set("Range", "bytes=0-6");
    expect(rangeRes.status).toBe(206);
    expect(rangeRes.headers["accept-ranges"]).toBe("bytes");
    expect(rangeRes.headers["content-range"]).toMatch(/^bytes 0-6\/\d+$/);
    expect(rangeRes.headers.etag).toBe(headRes.headers.etag);
    expect(rangeRes.text).toBe("PMTiles");

    const invalidRangeRes = await request(app)
      .get("/api/regions/poland/pmtiles")
      .set("Range", "bytes=999999-1000000");
    expect(invalidRangeRes.status).toBe(416);

    const nodesRes = await request(app).get(manifestBody.artifacts.nodes.url);
    expect(nodesRes.status).toBe(200);
    const edgesRes = await request(app).get(manifestBody.artifacts.edges.url);
    expect(edgesRes.status).toBe(200);
  });

  it("traces fragmented regional lines and returns connected nodes via SQLite index", async () => {
    const regionsRoot = await createTempRegionsFixture(true);
    const runtimeRoot = await mkdtemp(path.join(os.tmpdir(), "mdq-regions-runtime-"));
    tempDirs.push(runtimeRoot);

    const manifestRaw = JSON.parse(
      await (
        await import("node:fs/promises")
      ).readFile(path.join(regionsRoot, "poland", "manifest.json"), "utf-8"),
    ) as { artifacts: { nodes: { sha256: string }; edges: { sha256: string } } };

    const traceDir = path.join(runtimeRoot, "regions");
    await mkdir(traceDir, { recursive: true });
    const db = new DatabaseSync(path.join(traceDir, "poland_trace.sqlite"));
    db.exec(`
      CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
      CREATE TABLE nodes (
        id TEXT PRIMARY KEY, domain TEXT NOT NULL, node_type TEXT NOT NULL,
        name TEXT, lon REAL NOT NULL, lat REAL NOT NULL, voltage TEXT,
        operator TEXT, osm_id TEXT NOT NULL, grid_x INTEGER NOT NULL, grid_y INTEGER NOT NULL
      );
      CREATE TABLE edges (
        edge_id TEXT PRIMARY KEY, osm_id TEXT NOT NULL, domain TEXT NOT NULL,
        relation TEXT NOT NULL, name TEXT, voltage TEXT, operator TEXT,
        start_lon REAL NOT NULL, start_lat REAL NOT NULL,
        end_lon REAL NOT NULL, end_lat REAL NOT NULL,
        start_gx INTEGER NOT NULL, start_gy INTEGER NOT NULL,
        end_gx INTEGER NOT NULL, end_gy INTEGER NOT NULL,
        geom_geojson TEXT NOT NULL
      );
    `);
    db.prepare("INSERT INTO meta (key, value) VALUES (?, ?)").run(
      "schema_version",
      "regional_trace_sqlite/v2",
    );
    db.prepare("INSERT INTO meta (key, value) VALUES (?, ?)").run(
      "nodes_sha256",
      manifestRaw.artifacts.nodes.sha256,
    );
    db.prepare("INSERT INTO meta (key, value) VALUES (?, ?)").run(
      "edges_sha256",
      manifestRaw.artifacts.edges.sha256,
    );
    db.prepare(
      `INSERT INTO nodes (id, domain, node_type, name, lon, lat, voltage, operator, osm_id, grid_x, grid_y)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`,
    ).run(
      "osm:way:1",
      "power",
      "substation",
      "GPZ Start",
      18.5,
      50.1,
      "110000",
      "PSE",
      "1",
      4625,
      12525,
    );
    db.prepare(
      `INSERT INTO nodes (id, domain, node_type, name, lon, lat, voltage, operator, osm_id, grid_x, grid_y)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`,
    ).run(
      "osm:way:2",
      "power",
      "plant",
      "Elektrownia End",
      18.54,
      50.1,
      "110000",
      "PGE",
      "2",
      4635,
      12525,
    );

    const insertEdge = db.prepare(
      `INSERT INTO edges (edge_id, osm_id, domain, relation, name, voltage, operator,
        start_lon, start_lat, end_lon, end_lat, start_gx, start_gy, end_gx, end_gy, geom_geojson)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`,
    );
    insertEdge.run(
      "osm:way:10",
      "10",
      "power",
      "line",
      "Linia 110kV",
      "110000",
      "PSE",
      18.5,
      50.1,
      18.52,
      50.1,
      4625,
      12525,
      4630,
      12525,
      JSON.stringify({
        type: "LineString",
        coordinates: [
          [18.5, 50.1],
          [18.52, 50.1],
        ],
      }),
    );
    insertEdge.run(
      "osm:way:11",
      "11",
      "power",
      "line",
      "Linia 110kV",
      "110000",
      "PSE",
      18.52,
      50.1,
      18.54,
      50.1,
      4630,
      12525,
      4635,
      12525,
      JSON.stringify({
        type: "LineString",
        coordinates: [
          [18.52, 50.1],
          [18.54, 50.1],
        ],
      }),
    );
    db.close();

    const app = createApp({ regionDataPaths: { regionsRoot, runtimeRoot } });
    const traceRes = await request(app).get("/api/regions/poland/features/osm:way:10/trace");
    expect(traceRes.status).toBe(200);
    const traceBody = regionalTraceResponseSchema.parse(traceRes.body);
    expect(traceBody.segments.map((s) => s.id).sort()).toEqual(["osm:way:10", "osm:way:11"]);
    expect(traceBody.connected_nodes.map((n) => n.name).sort()).toEqual([
      "Elektrownia End",
      "GPZ Start",
    ]);

    const missingRes = await request(app).get("/api/regions/poland/features/osm:way:999/trace");
    expect(missingRes.status).toBe(404);
  });
});
