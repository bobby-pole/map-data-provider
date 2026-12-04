import type {
  MapPresentation,
  MapPresentationLayer,
  ProviderFeature,
  RegionalManifest,
} from "./types/api";

export const primaryDemoDomains = [
  "power",
  "emergency",
  "public",
  "transport",
  "bridges",
  "water",
  "gas",
  "sewer",
  "industrial",
] as const;

export type PreviewLayer = {
  artifact: MapPresentationLayer;
  domain: string;
  archiveUrl: string;
  archiveBounds: MapPresentation["archive"]["bounds"];
  archiveMinZoom: number;
  archiveMaxZoom: number;
  minZoom?: number;
  presentationOnly?: boolean;
};

export type PopupDetails = {
  title: string;
  source: string;
  confidence: string;
  readiness: string;
  limitations: string[];
};

export const transportRoadClasses = ["major", "secondary"] as const;
export type TransportRoadClass = (typeof transportRoadClasses)[number];

/** Network and representative geometry must be intentionally enabled. */
export function defaultLayerEnabled(layer: PreviewLayer): boolean {
  return layer.domain !== "transport";
}

export function transportRoadClassLabel(roadClass: TransportRoadClass): string {
  return {
    major: "Major roads",
    secondary: "Secondary roads",
  }[roadClass];
}

const REGIONAL_SOURCE_LAYER_TO_ARTIFACT_ID: Record<string, string> = {
  power_lines: "power.lines",
  power_assets: "power.assets",
  water_facilities: "water.facilities",
  water_pipelines: "water.pipelines",
  water_waterways: "water.waterways",
  gas_pipelines: "gas.pipelines",
  district_heating_plants: "district_heating.plants",
  sewer_facilities: "sewer.facilities",
  telecom_towers: "telecom.towers",
  emergency_facilities: "emergency.facilities",
  public_administration: "public.administration",
  transport_nodes: "transport.nodes",
  transport_roads: "transport.roads",
  transport_railways: "transport.railways",
  bridges_structures: "bridges.bridges",
  industrial_sites: "industrial.sites",
};

export function regionalManifestToPreviewLayers(manifest: RegionalManifest): PreviewLayer[] {
  const minZooms = manifest.pmtiles_layers.map((l) => l.min_zoom);
  const maxZooms = manifest.pmtiles_layers.map((l) => l.max_zoom);
  const archiveMinZoom = minZooms.length ? Math.min(...minZooms) : 5;
  const archiveMaxZoom = maxZooms.length ? Math.max(...maxZooms) : 14;

  return manifest.pmtiles_layers.map((layer) => {
    const artifactId =
      REGIONAL_SOURCE_LAYER_TO_ARTIFACT_ID[layer.source_layer] ??
      layer.source_layer.replace("_", ".");
    return {
      domain: layer.domain,
      archiveUrl: manifest.artifacts.pmtiles.url,
      archiveBounds: manifest.bbox,
      archiveMinZoom,
      archiveMaxZoom,
      minZoom: layer.min_zoom,
      presentationOnly: layer.presentation_only,
      artifact: {
        artifact_id: artifactId,
        source_layer: layer.source_layer,
        feature_count: layer.feature_count,
        source: manifest.source,
        confidence: manifest.source_confidence,
        readiness: "ready",
        limitations: [],
        attribution: manifest.attribution,
        source_provenance: [
          { source_id: manifest.source_registry_id, contribution_role: "primary" },
        ],
      },
    };
  });
}

export function configuredPreviewLayers(presentations: MapPresentation[]): PreviewLayer[] {
  return presentations.flatMap((presentation) =>
    presentation.layers
      .filter((artifact) => !isInspectionPointArtifact(artifact.artifact_id))
      .map((artifact) => ({
        artifact,
        domain: presentation.domain,
        archiveUrl: presentation.archive_url,
        archiveBounds: presentation.archive.bounds,
        archiveMinZoom: presentation.archive.min_zoom,
        archiveMaxZoom: presentation.archive.max_zoom,
      })),
  );
}

/** A missing primary presentation is an incomplete snapshot, never evidence of absent infrastructure. */
export function missingPrimaryDemoDomains(
  presentations: Array<Pick<MapPresentation, "domain">>,
): string[] {
  const delivered = new Set(presentations.map((presentation) => presentation.domain));
  return primaryDemoDomains.filter((domain) => !delivered.has(domain));
}

/** Inspection samples remain in the exported provider pack, not in the map preview. */
export function isInspectionPointArtifact(artifactId: string): boolean {
  return artifactId.endsWith(".inspection_points");
}

export function previewLayerKey(layer: PreviewLayer): string {
  return `${layer.domain}:${layer.artifact.artifact_id}`;
}

export function popupDetails(feature: ProviderFeature, layer: PreviewLayer): PopupDetails {
  const properties = feature.properties;
  const limitations = stringList(properties.limitations, layer.artifact.limitations);
  return {
    title:
      stringValue(properties.name) ??
      stringValue(properties.asset_type) ??
      stringValue(properties.node_type) ??
      stringValue(properties.category) ??
      stringValue(properties.feature_type) ??
      layer.artifact.artifact_id,
    source: stringValue(properties.source) ?? layer.artifact.source,
    confidence:
      stringValue(properties.confidence) ??
      stringValue(properties.source_confidence) ??
      layer.artifact.confidence,
    readiness: layer.artifact.readiness,
    limitations,
  };
}

export function sourceAttribution(layer: PreviewLayer): string {
  return layer.artifact.attribution || layer.artifact.source;
}

function stringValue(value: unknown): string | undefined {
  return typeof value === "string" && value.trim() ? value : undefined;
}

function stringList(value: unknown, fallback: string[]): string[] {
  if (Array.isArray(value) && value.every((item) => typeof item === "string")) {
    return value;
  }
  if (typeof value === "string" && value.trim()) {
    return value
      .split(";")
      .map((item) => item.trim())
      .filter(Boolean);
  }
  return fallback;
}
