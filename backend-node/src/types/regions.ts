import { z } from "zod";

import { providerIdentifierSchema } from "./common.js";

const sha256HexSchema = z.string().regex(/^[0-9a-f]{64}$/);

export const regionalArtifactEntrySchema = z.object({
  path: z.string().min(1),
  url: z.string().min(1),
  sha256: sha256HexSchema,
  size_bytes: z.number().int().nonnegative(),
  row_count: z.number().int().nonnegative().optional(),
});

export const regionalPmtilesLayerSchema = z.object({
  source_layer: z.string().min(1),
  domain: providerIdentifierSchema,
  geometry: z.enum(["point", "line", "polygon", "mixed"]),
  min_zoom: z.number().int().min(0).max(22),
  max_zoom: z.number().int().min(0).max(22),
  presentation_only: z.boolean(),
  feature_count: z.number().int().nonnegative(),
});

export const regionalManifestSchema = z.object({
  schema_version: z.literal("regional_manifest/v1"),
  pmtiles_schema: z.literal("regional_v1"),
  region_id: providerIdentifierSchema,
  version: z.string().min(1),
  generated_at: z.string().min(1),
  bbox: z.tuple([z.number(), z.number(), z.number(), z.number()]),
  source_registry_id: z.literal("openstreetmap"),
  source: z.literal("openstreetmap"),
  source_confidence: z.enum(["high", "medium", "low"]),
  attribution: z.string().min(1),
  license: z.literal("ODbL-1.0"),
  artifacts: z.object({
    pmtiles: regionalArtifactEntrySchema,
    nodes: regionalArtifactEntrySchema,
    edges: regionalArtifactEntrySchema,
  }),
  pmtiles_layers: z.array(regionalPmtilesLayerSchema),
});

export const regionalSummarySchema = z.object({
  region_id: providerIdentifierSchema,
  version: z.string().min(1),
  generated_at: z.string().min(1),
  pmtiles_schema: z.literal("regional_v1"),
  bbox: z.tuple([z.number(), z.number(), z.number(), z.number()]),
  manifest_url: z.string().min(1),
});

export const regionalListResponseSchema = z.object({
  response_version: z.literal("provider_region_list/v1"),
  regions: z.array(regionalSummarySchema),
});

export type RegionalManifest = z.infer<typeof regionalManifestSchema>;
export type RegionalSummary = z.infer<typeof regionalSummarySchema>;
export type RegionalListResponse = z.infer<typeof regionalListResponseSchema>;
