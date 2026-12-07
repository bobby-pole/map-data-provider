export const DEFAULT_DELIVERY_AOI_ID = "rybnik_35km";

export type DeliveryReportTarget = "regional" | "runtime_aoi" | "default_aoi";

export function isRuntimeAcquisitionReport(aoiId: string | null | undefined): boolean {
  return Boolean(aoiId && aoiId !== DEFAULT_DELIVERY_AOI_ID);
}

export function reportTargetKind(
  mode: "regional" | "aoi",
  aoiId: string | null | undefined,
): DeliveryReportTarget {
  if (mode === "regional") {
    return "regional";
  }
  return isRuntimeAcquisitionReport(aoiId) ? "runtime_aoi" : "default_aoi";
}
