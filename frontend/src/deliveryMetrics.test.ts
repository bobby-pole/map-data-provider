import { describe, expect, it } from "vitest";

import {
  DEFAULT_DELIVERY_AOI_ID,
  isRuntimeAcquisitionReport,
  reportTargetKind,
} from "./deliveryReport";

describe("delivery report selection", () => {
  it("keeps the static benchmark for the default Rybnik snapshot", () => {
    expect(DEFAULT_DELIVERY_AOI_ID).toBe("rybnik_35km");
    expect(isRuntimeAcquisitionReport(DEFAULT_DELIVERY_AOI_ID)).toBe(false);
    expect(isRuntimeAcquisitionReport(null)).toBe(false);
    expect(reportTargetKind("aoi", DEFAULT_DELIVERY_AOI_ID)).toBe("default_aoi");
    expect(reportTargetKind("aoi", undefined)).toBe("default_aoi");
  });

  it("uses AOI-scoped acquisition evidence for a prepared custom snapshot", () => {
    expect(isRuntimeAcquisitionReport("aoi_custom_123")).toBe(true);
    expect(reportTargetKind("aoi", "aoi_custom_123")).toBe("runtime_aoi");
  });

  it("selects the regional snapshot report when regional mode is active", () => {
    expect(reportTargetKind("regional", undefined)).toBe("regional");
    expect(reportTargetKind("regional", DEFAULT_DELIVERY_AOI_ID)).toBe("regional");
  });
});
