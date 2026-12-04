import { describe, expect, it } from "vitest";

import {
  configuredPreviewLayers,
  defaultLayerEnabled,
  isInspectionPointArtifact,
  missingPrimaryDemoDomains,
  popupDetails,
  previewLayerKey,
  regionalManifestToPreviewLayers,
  sourceAttribution,
  transportRoadClassLabel,
} from "./previewCatalog";
import type { MapPresentation, RegionalManifest } from "./types/api";

const fixturePresentation: MapPresentation = {
  response_version: "provider_map_presentation_read/v1",
  presentation_version: "provider_map_presentation/v1",
  aoi_id: "fixture_aoi",
  domain: "water",
  archive: {
    format: "pmtiles",
    size_bytes: 300,
    min_zoom: 7,
    max_zoom: 14,
    bounds: [18.4, 50, 18.7, 50.3],
  },
  attribution: "© OpenStreetMap contributors",
  archive_url: "/api/aoi/fixture_aoi/presentations/water/archive",
  layers: [
    {
      artifact_id: "water.main",
      source_layer: "water_main",
      feature_count: 1,
      source: "Fixture source",
      confidence: "medium",
      readiness: "usable_with_limitations",
      limitations: ["Pack limitation."],
      attribution: "© OpenStreetMap contributors",
      source_provenance: [{ source_id: "openstreetmap", contribution_role: "primary" }],
    },
    {
      artifact_id: "water.assets",
      source_layer: "water_assets",
      feature_count: 1,
      source: "Fixture source",
      confidence: "medium",
      readiness: "usable_with_limitations",
      limitations: ["Pack limitation."],
      attribution: "© OpenStreetMap contributors",
      source_provenance: [{ source_id: "openstreetmap", contribution_role: "primary" }],
    },
  ],
};

describe("manifest-driven preview catalog", () => {
  it("creates a toggleable layer from compact presentation metadata without a hard-coded domain", () => {
    const layers = configuredPreviewLayers([fixturePresentation]);
    expect(layers.map(previewLayerKey)).toEqual(["water:water.main", "water:water.assets"]);
    expect(layers[0]?.domain).toBe("water");
    expect(layers[0] && sourceAttribution(layers[0])).toBe("© OpenStreetMap contributors");
    expect(layers[0]?.archiveUrl).toContain("/presentations/water/archive");
  });

  it("uses rendered MVT fields with manifest readiness and limitations", () => {
    const [layer] = configuredPreviewLayers([fixturePresentation]);
    if (!layer) {
      throw new Error("Expected fixture layer.");
    }
    expect(
      popupDetails(
        {
          type: "Feature",
          properties: {
            category: "water main",
            confidence: "high",
            limitations: "Feature limitation.",
          },
          geometry: { type: "Point", coordinates: [18.5, 50.1] },
        },
        layer,
      ),
    ).toEqual({
      title: "water main",
      source: "Fixture source",
      confidence: "high",
      readiness: "usable_with_limitations",
      limitations: ["Feature limitation."],
    });
  });

  it("keeps transport layers opt-in and gives every road class an explicit label", () => {
    const transportLayers = configuredPreviewLayers([
      { ...fixturePresentation, domain: "transport" },
    ]);
    expect(defaultLayerEnabled(transportLayers[0])).toBe(false);
    expect(defaultLayerEnabled(configuredPreviewLayers([fixturePresentation])[0])).toBe(true);
    expect(transportRoadClassLabel("major")).toBe("Major roads");
    expect(transportRoadClassLabel("secondary")).toBe("Secondary roads");
  });

  it("keeps inspection samples in the provider pack but out of the map preview", () => {
    const layers = configuredPreviewLayers([
      {
        ...fixturePresentation,
        layers: [
          ...fixturePresentation.layers,
          { ...fixturePresentation.layers[0], artifact_id: "water.inspection_points" },
        ],
      },
    ]);
    expect(layers.map((layer) => layer.artifact.artifact_id)).not.toContain(
      "water.inspection_points",
    );
    expect(isInspectionPointArtifact("gas.inspection_points")).toBe(true);
    expect(isInspectionPointArtifact("water.facilities")).toBe(false);
  });

  it("identifies primary domains absent from an incomplete Rybnik snapshot", () => {
    expect(
      missingPrimaryDemoDomains([fixturePresentation, { ...fixturePresentation, domain: "power" }]),
    ).toEqual(["emergency", "public", "transport", "bridges", "gas", "sewer", "industrial"]);
  });

  it("maps a regional_manifest/v1 Poland manifest into PreviewLayer entries", () => {
    const manifest: RegionalManifest = {
      schema_version: "regional_manifest/v1",
      pmtiles_schema: "regional_v1",
      region_id: "poland",
      version: "2026-12-04T13:41:10Z",
      generated_at: "2026-12-04T13:41:10Z",
      bbox: [14.12, 49.0, 24.15, 54.84],
      source_registry_id: "openstreetmap",
      source: "openstreetmap",
      source_confidence: "medium",
      attribution: "© OpenStreetMap contributors",
      license: "ODbL-1.0",
      artifacts: {
        pmtiles: {
          path: "poland_infra.pmtiles",
          url: "/api/regions/poland/pmtiles",
          sha256: "a".repeat(64),
          size_bytes: 426220141,
        },
        nodes: {
          path: "poland_nodes.parquet",
          url: "/api/regions/poland/artifacts/poland_nodes.parquet",
          sha256: "b".repeat(64),
          size_bytes: 11085130,
          row_count: 202649,
        },
        edges: {
          path: "poland_edges.parquet",
          url: "/api/regions/poland/artifacts/poland_edges.parquet",
          sha256: "c".repeat(64),
          size_bytes: 44919549,
          row_count: 140064,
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
          feature_count: 135650,
        },
        {
          source_layer: "transport_roads",
          domain: "transport",
          geometry: "line",
          min_zoom: 6,
          max_zoom: 14,
          presentation_only: true,
          feature_count: 417461,
        },
      ],
    };

    const layers = regionalManifestToPreviewLayers(manifest);
    expect(layers).toHaveLength(2);
    expect(layers[0]).toMatchObject({
      domain: "power",
      archiveUrl: "/api/regions/poland/pmtiles",
      archiveBounds: [14.12, 49.0, 24.15, 54.84],
      archiveMinZoom: 5,
      archiveMaxZoom: 14,
      minZoom: 5,
      presentationOnly: false,
    });
    expect(layers[0]?.artifact.artifact_id).toBe("power.lines");
    expect(layers[0]?.artifact.source_layer).toBe("power_lines");
    expect(layers[1]?.artifact.artifact_id).toBe("transport.roads");
    expect(defaultLayerEnabled(layers[0])).toBe(true);
    expect(defaultLayerEnabled(layers[1])).toBe(false);
  });
});
