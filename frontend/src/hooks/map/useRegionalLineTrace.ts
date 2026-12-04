import { useEffect, useState } from "react";

import type { SelectedProviderFeature } from "../../inspection";
import type { RegionalTraceResponse } from "../../types/api";

export function useRegionalLineTrace({
  regionId,
  selected,
}: {
  regionId?: string;
  selected: SelectedProviderFeature | null;
}): {
  trace: RegionalTraceResponse | null;
  loading: boolean;
} {
  const [result, setResult] = useState<{
    key: string;
    trace: RegionalTraceResponse | null;
  } | null>(null);

  const featureId =
    typeof selected?.feature.properties.id === "string" ? selected.feature.properties.id : null;
  const geomType = selected?.feature.geometry?.type;
  const isLine = geomType === "LineString" || geomType === "MultiLineString";
  const requestKey = regionId && featureId && isLine ? `${regionId}::${featureId}` : null;

  useEffect(() => {
    if (!regionId || !featureId || !isLine || !requestKey) {
      return;
    }
    let cancelled = false;
    void fetch(
      `/api/regions/${encodeURIComponent(regionId)}/features/${encodeURIComponent(featureId)}/trace`,
    )
      .then(async (response) => {
        if (!response.ok) {
          return null;
        }
        return (await response.json()) as RegionalTraceResponse;
      })
      .then((data) => {
        if (!cancelled) {
          setResult({ key: requestKey, trace: data });
        }
      })
      .catch(() => {
        if (!cancelled) {
          setResult({ key: requestKey, trace: null });
        }
      });
    return () => {
      cancelled = true;
    };
  }, [regionId, featureId, isLine, requestKey]);

  if (!requestKey) {
    return { trace: null, loading: false };
  }
  if (!result || result.key !== requestKey) {
    return { trace: null, loading: true };
  }
  return { trace: result.trace, loading: false };
}
