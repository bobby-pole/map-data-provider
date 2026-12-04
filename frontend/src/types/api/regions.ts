export type RegionalArtifactEntry = {
  path: string;
  url: string;
  sha256: string;
  size_bytes: number;
  row_count?: number;
};

export type RegionalPmtilesLayer = {
  source_layer: string;
  domain: string;
  geometry: "point" | "line" | "polygon" | "mixed";
  min_zoom: number;
  max_zoom: number;
  presentation_only: boolean;
  feature_count: number;
};

export type RegionalManifest = {
  schema_version: "regional_manifest/v1";
  pmtiles_schema: "regional_v1";
  region_id: string;
  version: string;
  generated_at: string;
  bbox: [number, number, number, number];
  source_registry_id: string;
  source: string;
  source_confidence: "high" | "medium" | "low";
  attribution: string;
  license: string;
  artifacts: {
    pmtiles: RegionalArtifactEntry;
    nodes: RegionalArtifactEntry;
    edges: RegionalArtifactEntry;
  };
  pmtiles_layers: RegionalPmtilesLayer[];
};

export type RegionalSummary = {
  region_id: string;
  version: string;
  generated_at: string;
  pmtiles_schema: "regional_v1";
  bbox: [number, number, number, number];
  manifest_url: string;
};

export type RegionalListResponse = {
  response_version: "provider_region_list/v1";
  regions: RegionalSummary[];
};

export type RegionalTraceSegment = {
  id: string;
  osm_id: string;
  name: string | null;
  voltage: string | null;
  operator: string | null;
  geometry: {
    type: "LineString";
    coordinates: Array<[number, number]>;
  };
};

export type RegionalTraceNode = {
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

export type RegionalTraceResponse = {
  region_id: string;
  feature_id: string;
  domain: string;
  segments: RegionalTraceSegment[];
  connected_nodes: RegionalTraceNode[];
  endpoints: {
    start: [number, number];
    end: [number, number];
  };
};
