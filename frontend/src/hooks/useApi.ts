import { useEffect, useState } from "react";

import type {
  IssueReviewStatus,
  MapPresentation,
  MapPresentationListResponse,
  ProviderIssue,
  RegionalListResponse,
  RegionalManifest,
  RegionalSummary,
  SourceAvailabilityReport,
} from "../types/api";

async function fetchJson<T>(path: string): Promise<T> {
  const response = await fetch(path);
  if (!response.ok) {
    throw new Error(`${path}: HTTP ${response.status}`);
  }
  return response.json() as Promise<T>;
}

export function useProviderPreview(aoiId?: string, refreshToken?: string | null) {
  const [presentations, setPresentations] = useState<MapPresentation[]>([]);
  const [issues, setIssues] = useState<ProviderIssue[]>([]);
  const [sourceAvailability, setSourceAvailability] = useState<SourceAvailabilityReport | null>(
    null,
  );
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!aoiId) {
      return;
    }
    let cancelled = false;
    void Promise.all([
      fetchJson<MapPresentationListResponse>(`/api/aoi/${encodeURIComponent(aoiId)}/presentations`),
      fetchJson<{ aoi_id: string; issues: ProviderIssue[] }>(
        `/api/aoi/${encodeURIComponent(aoiId)}/issues`,
      ).catch(() => ({ aoi_id: aoiId, issues: [] })),
      fetchJson<SourceAvailabilityReport>(
        `/api/aoi/${encodeURIComponent(aoiId)}/source-availability`,
      ).catch(() => null),
    ])
      .then(([presentationData, issueData, availabilityData]) => {
        if (cancelled) {
          return;
        }
        setPresentations(presentationData.presentations);
        setIssues(issueData.issues);
        setSourceAvailability(availabilityData);
        setError(null);
      })
      .catch((reason: unknown) => {
        if (!cancelled) {
          setError(reason instanceof Error ? reason.message : String(reason));
        }
      });
    return () => {
      cancelled = true;
    };
  }, [aoiId, refreshToken]);

  async function updateReview(
    issue: ProviderIssue,
    status: Exclude<IssueReviewStatus, "open">,
    note: string,
  ): Promise<void> {
    if (!aoiId) {
      throw new Error("Prepare an AOI before reviewing a provider issue.");
    }
    try {
      const response = await fetch(
        `/api/aoi/${encodeURIComponent(aoiId)}/issues/${encodeURIComponent(issue.id)}/review`,
        {
          method: "PATCH",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({
            status,
            note: note || null,
            expected_updated_at: issue.review.updated_at,
          }),
        },
      );
      if (!response.ok) {
        throw new Error(`Review update: HTTP ${response.status}`);
      }
      const updated = (await response.json()) as ProviderIssue;
      setIssues((current) => current.map((item) => (item.id === updated.id ? updated : item)));
      setError(null);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
      throw reason;
    }
  }

  return { aoiId, presentations, issues, sourceAvailability, updateReview, error };
}

export function useRegionalPreview(preferredRegionId = "poland", enabled = true) {
  const [regions, setRegions] = useState<RegionalSummary[]>([]);
  const [activeRegionId, setActiveRegionId] = useState<string | null>(null);
  const [manifest, setManifest] = useState<RegionalManifest | null>(null);
  const [settled, setSettled] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!enabled) {
      return;
    }
    let cancelled = false;
    void fetchJson<RegionalListResponse>("/api/regions")
      .then(async (list) => {
        if (cancelled) {
          return;
        }
        setRegions(list.regions);
        const target =
          list.regions.find((region) => region.region_id === preferredRegionId) ?? list.regions[0];
        if (!target) {
          setActiveRegionId(null);
          setManifest(null);
          setSettled(true);
          return;
        }
        const loaded = await fetchJson<RegionalManifest>(target.manifest_url);
        if (cancelled) {
          return;
        }
        setActiveRegionId(loaded.region_id);
        setManifest(loaded);
        setError(null);
        setSettled(true);
      })
      .catch((reason: unknown) => {
        if (!cancelled) {
          setError(reason instanceof Error ? reason.message : String(reason));
          setSettled(true);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [preferredRegionId, enabled]);

  const loading = enabled && !settled;
  return { regions, activeRegionId, manifest, loading, error };
}
