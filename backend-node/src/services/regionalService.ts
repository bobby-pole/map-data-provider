import { open, readdir, stat } from "node:fs/promises";
import path from "node:path";

import { providerIdentifierSchema, sourceRegistryV2Schema } from "../types/provider.js";
import {
  type RegionalManifest,
  regionalManifestSchema,
  type RegionalSummary,
  type RegionalTraceResponse,
} from "../types/regions.js";
import {
  isMissingFile,
  notFound,
  parseSingleByteRange,
  projectRoot,
  ProviderDataError,
  type ProviderDataPaths,
  readJson,
  registryPathFor,
  resolvePackPath,
  validateIdentifier,
} from "./providerPaths.js";
import { ensureRegionTraceIndex, queryRegionalTrace } from "./regionalTraceService.js";

export const defaultRegionsRoot =
  process.env.MDQ_REGIONS_ROOT ?? path.join(projectRoot, "backend", "data", "regions");

export const defaultRuntimeRoot =
  process.env.MDQ_RUNTIME_ROOT ?? path.join(projectRoot, "backend", "data", "runtime");

export type RegionDataPaths = ProviderDataPaths & {
  regionsRoot?: string;
  runtimeRoot?: string;
};

export type RegionPmtilesInfo = {
  filePath: string;
  totalSize: number;
  etag: string;
};

export type RegionPmtilesRange = {
  start: number;
  end: number;
  totalSize: number;
  bytes: Buffer;
  etag: string;
};

export type RegionArtifactFile = {
  filePath: string;
  fileName: string;
  sizeBytes: number;
  etag: string;
};

function regionsRootFor(dataPaths?: RegionDataPaths): string {
  return dataPaths?.regionsRoot ?? defaultRegionsRoot;
}

function runtimeRootFor(dataPaths?: RegionDataPaths): string {
  return dataPaths?.runtimeRoot ?? defaultRuntimeRoot;
}

async function assertOpenStreetMapRegistryEligible(dataPaths?: RegionDataPaths): Promise<void> {
  const raw = await readJson(registryPathFor(dataPaths), "source registry");
  const registry = sourceRegistryV2Schema.parse(raw);
  const osm = registry.sources.find((source) => source.id === "openstreetmap");
  if (!osm || osm.distribution.public_export !== "allowed") {
    throw notFound("OpenStreetMap source is not eligible for public regional export.");
  }
}

export async function getRegionManifest(
  regionId: string,
  dataPaths?: RegionDataPaths,
): Promise<RegionalManifest> {
  validateIdentifier(regionId, "regionId");
  await assertOpenStreetMapRegistryEligible(dataPaths);
  const regionRoot = resolvePackPath(regionsRootFor(dataPaths), regionId);
  const manifestPath = resolvePackPath(regionRoot, "manifest.json");
  const raw = await readJson(manifestPath, `regional manifest for '${regionId}'`);
  const parsed = regionalManifestSchema.safeParse(raw);
  if (!parsed.success) {
    throw notFound(`Invalid regional manifest for '${regionId}'.`);
  }
  const manifest = parsed.data;
  if (manifest.region_id !== regionId) {
    throw notFound(`Regional manifest region_id mismatch for '${regionId}'.`);
  }
  resolvePackPath(regionRoot, manifest.artifacts.pmtiles.path);
  resolvePackPath(regionRoot, manifest.artifacts.nodes.path);
  resolvePackPath(regionRoot, manifest.artifacts.edges.path);
  return manifest;
}

export async function listRegions(dataPaths?: RegionDataPaths): Promise<RegionalSummary[]> {
  const root = regionsRootFor(dataPaths);
  let entries;
  try {
    entries = await readdir(root, { withFileTypes: true });
  } catch (error) {
    if (isMissingFile(error)) {
      return [];
    }
    throw error;
  }
  const summaries = await Promise.all(
    entries
      .filter(
        (entry) => entry.isDirectory() && providerIdentifierSchema.safeParse(entry.name).success,
      )
      .map(async (entry) => {
        try {
          const manifest = await getRegionManifest(entry.name, dataPaths);
          return {
            region_id: manifest.region_id,
            version: manifest.version,
            generated_at: manifest.generated_at,
            pmtiles_schema: manifest.pmtiles_schema,
            bbox: manifest.bbox,
            manifest_url: `/api/regions/${manifest.region_id}/manifest`,
          } satisfies RegionalSummary;
        } catch (error) {
          if (error instanceof ProviderDataError && error.kind === "not_found") {
            return null;
          }
          throw error;
        }
      }),
  );
  return summaries
    .filter((item): item is RegionalSummary => item !== null)
    .sort((left, right) => left.region_id.localeCompare(right.region_id));
}

export async function getRegionPmtilesInfo(
  regionId: string,
  dataPaths?: RegionDataPaths,
): Promise<RegionPmtilesInfo> {
  const manifest = await getRegionManifest(regionId, dataPaths);
  const regionRoot = resolvePackPath(regionsRootFor(dataPaths), regionId);
  const filePath = resolvePackPath(regionRoot, manifest.artifacts.pmtiles.path);
  const fileStat = await stat(filePath).catch((error: unknown) => {
    if (isMissingFile(error)) {
      throw notFound(`Missing regional PMTiles archive for '${regionId}'.`);
    }
    throw error;
  });
  if (fileStat.size !== manifest.artifacts.pmtiles.size_bytes) {
    throw notFound(`Regional PMTiles archive size mismatch for '${regionId}'.`);
  }
  return {
    filePath,
    totalSize: fileStat.size,
    etag: `"${manifest.artifacts.pmtiles.sha256}"`,
  };
}

export async function getRegionPmtilesRange(
  regionId: string,
  rangeHeader: string | undefined,
  dataPaths?: RegionDataPaths,
  info?: RegionPmtilesInfo,
): Promise<RegionPmtilesRange> {
  const archive = info ?? (await getRegionPmtilesInfo(regionId, dataPaths));
  const range = parseSingleByteRange(rangeHeader, archive.totalSize, "Regional PMTiles archive");
  const handle = await open(archive.filePath, "r");
  try {
    const bytes = Buffer.alloc(range.end - range.start + 1);
    const { bytesRead } = await handle.read(bytes, 0, bytes.length, range.start);
    return {
      start: range.start,
      end: range.start + bytesRead - 1,
      totalSize: archive.totalSize,
      bytes: bytesRead === bytes.length ? bytes : bytes.subarray(0, bytesRead),
      etag: archive.etag,
    };
  } finally {
    await handle.close();
  }
}

export async function getRegionArtifactFile(
  regionId: string,
  artifactName: string,
  dataPaths?: RegionDataPaths,
): Promise<RegionArtifactFile> {
  validateIdentifier(regionId, "regionId");
  if (
    !artifactName ||
    artifactName.includes("/") ||
    artifactName.includes("\\") ||
    artifactName.includes("..") ||
    !/^[a-z0-9_]+\.parquet$/.test(artifactName)
  ) {
    throw new ProviderDataError(
      "invalid_request",
      "artifactName must be a valid Parquet filename without path segments.",
    );
  }
  const manifest = await getRegionManifest(regionId, dataPaths);
  const allowedEntries = [manifest.artifacts.nodes, manifest.artifacts.edges];
  const matched = allowedEntries.find((entry) => entry.path === artifactName);
  if (!matched) {
    throw notFound(`Regional artifact '${artifactName}' does not exist for '${regionId}'.`);
  }
  const regionRoot = resolvePackPath(regionsRootFor(dataPaths), regionId);
  const filePath = resolvePackPath(regionRoot, matched.path);
  const fileStat = await stat(filePath).catch((error: unknown) => {
    if (isMissingFile(error)) {
      throw notFound(`Missing regional artifact '${artifactName}' for '${regionId}'.`);
    }
    throw error;
  });
  if (fileStat.size !== matched.size_bytes) {
    throw notFound(`Regional artifact size mismatch for '${artifactName}'.`);
  }
  return {
    filePath,
    fileName: matched.path,
    sizeBytes: fileStat.size,
    etag: `"${matched.sha256}"`,
  };
}

export async function traceRegionFeature(
  regionId: string,
  featureId: string,
  dataPaths?: RegionDataPaths,
): Promise<RegionalTraceResponse> {
  validateIdentifier(regionId, "regionId");
  const manifest = await getRegionManifest(regionId, dataPaths);
  const regionRoot = resolvePackPath(regionsRootFor(dataPaths), regionId);
  const sqlitePath = await ensureRegionTraceIndex(
    regionId,
    manifest,
    regionRoot,
    runtimeRootFor(dataPaths),
    projectRoot,
  );
  return queryRegionalTrace(sqlitePath, regionId, featureId);
}
