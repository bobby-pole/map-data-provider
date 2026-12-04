import { Router } from "express";

import { ProviderDataError } from "../services/providerPaths.js";
import {
  getRegionArtifactFile,
  getRegionManifest,
  getRegionPmtilesInfo,
  getRegionPmtilesRange,
  listRegions,
  type RegionDataPaths,
  traceRegionFeature,
} from "../services/regionalService.js";
import { providerErrorSchema } from "../types/provider.js";
import {
  regionalListResponseSchema,
  regionalManifestSchema,
  regionalTraceResponseSchema,
} from "../types/regions.js";
import { matchesIfNoneMatch, respondWithProviderError } from "./aoi/shared.js";

const PMTILES_CORS_HEADERS = {
  "access-control-allow-origin": "*",
  "access-control-allow-methods": "GET, HEAD, OPTIONS",
  "access-control-allow-headers": "Range, If-None-Match",
  "access-control-expose-headers": "Content-Length, Content-Range, Accept-Ranges, ETag",
};

export function createRegionsRouter(options?: { regionDataPaths?: RegionDataPaths }): Router {
  const router = Router();
  const dataPaths = options?.regionDataPaths;

  router.get("/", async (_request, response) => {
    try {
      const regions = await listRegions(dataPaths);
      response.status(200).json(
        regionalListResponseSchema.parse({
          response_version: "provider_region_list/v1",
          regions,
        }),
      );
    } catch (error) {
      respondWithProviderError(response, error);
    }
  });

  router.get("/:regionId/manifest", async (request, response) => {
    try {
      const manifest = await getRegionManifest(request.params.regionId, dataPaths);
      response.status(200).json(regionalManifestSchema.parse(manifest));
    } catch (error) {
      respondWithProviderError(response, error);
    }
  });

  router.options("/:regionId/pmtiles", (_request, response) => {
    response.status(204).set(PMTILES_CORS_HEADERS).end();
  });

  router.head("/:regionId/pmtiles", async (request, response) => {
    try {
      const info = await getRegionPmtilesInfo(request.params.regionId, dataPaths);
      response
        .status(200)
        .set({
          ...PMTILES_CORS_HEADERS,
          "accept-ranges": "bytes",
          "content-length": String(info.totalSize),
          "content-type": "application/vnd.pmtiles",
          etag: info.etag,
          "cache-control": "public, max-age=0, must-revalidate",
        })
        .end();
    } catch (error) {
      respondWithProviderError(response, error);
    }
  });

  router.get("/:regionId/pmtiles", async (request, response) => {
    try {
      const info = await getRegionPmtilesInfo(request.params.regionId, dataPaths);
      if (matchesIfNoneMatch(request.header("if-none-match"), info.etag)) {
        response
          .status(304)
          .set({
            ...PMTILES_CORS_HEADERS,
            etag: info.etag,
            "cache-control": "public, max-age=0, must-revalidate",
          })
          .end();
        return;
      }
      const archive = await getRegionPmtilesRange(
        request.params.regionId,
        request.header("range"),
        dataPaths,
        info,
      );
      response
        .status(206)
        .set({
          ...PMTILES_CORS_HEADERS,
          "accept-ranges": "bytes",
          "content-range": `bytes ${archive.start}-${archive.end}/${archive.totalSize}`,
          "content-length": String(archive.bytes.length),
          "content-type": "application/vnd.pmtiles",
          etag: archive.etag,
          "cache-control": "public, max-age=0, must-revalidate",
        })
        .send(archive.bytes);
    } catch (error) {
      if (
        error instanceof ProviderDataError &&
        error.kind === "invalid_request" &&
        error.message.includes("range")
      ) {
        response
          .status(416)
          .set({
            ...PMTILES_CORS_HEADERS,
            "content-range": "bytes */0",
          })
          .json(providerErrorSchema.parse({ error: error.kind, message: error.message }));
        return;
      }
      respondWithProviderError(response, error);
    }
  });

  router.get("/:regionId/artifacts/:artifactName", async (request, response) => {
    try {
      const artifact = await getRegionArtifactFile(
        request.params.regionId,
        request.params.artifactName,
        dataPaths,
      );
      response.set({
        "content-type": "application/vnd.apache.parquet",
        "content-length": String(artifact.sizeBytes),
        "content-disposition": `attachment; filename="${artifact.fileName}"`,
        etag: artifact.etag,
        "cache-control": "public, max-age=0, must-revalidate",
      });
      response.sendFile(artifact.filePath);
    } catch (error) {
      respondWithProviderError(response, error);
    }
  });

  router.get("/:regionId/features/:featureId/trace", async (request, response) => {
    try {
      const trace = await traceRegionFeature(
        request.params.regionId,
        request.params.featureId,
        dataPaths,
      );
      response.status(200).json(regionalTraceResponseSchema.parse(trace));
    } catch (error) {
      respondWithProviderError(response, error);
    }
  });

  return router;
}
