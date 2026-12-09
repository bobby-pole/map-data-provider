import { describe, expect, it } from "vitest";

import {
  baseMapRasterPaint,
  isLinePresentationLayer,
  openStreetMapBasemap,
  POWER_VOLTAGE_TIERS,
  powerVoltageLabelMinZoom,
  presentationColor,
  referenceRasterInsertionPoint,
  supportStyle,
  visualBasemapOptions,
  voltageLineColor,
  voltageLineWidth,
} from "./mapStyle";

describe("MapLibre presentation style policy", () => {
  it("renders line source layers as lines and asset layers as inspectable points", () => {
    expect(isLinePresentationLayer("power_lines")).toBe(true);
    expect(isLinePresentationLayer("transport.roads")).toBe(true);
    expect(isLinePresentationLayer("transport.railways")).toBe(true);
    expect(isLinePresentationLayer("transport_roads")).toBe(true);
    expect(isLinePresentationLayer("transport_railways")).toBe(true);
    expect(isLinePresentationLayer("power_assets")).toBe(false);
    expect(isLinePresentationLayer("transport.stations")).toBe(false);
  });

  it("uses a deterministic, bounded palette for manifest layers", () => {
    expect(presentationColor(0)).toBe("#f59e0b");
    expect(presentationColor(4)).toBe("#f59e0b");
  });

  it("uses the standard OSM raster endpoint only as an attributed online basemap", () => {
    expect(openStreetMapBasemap.tileUrlTemplate).toBe(
      "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
    );
    expect(openStreetMapBasemap.attribution).toContain("OpenStreetMap contributors");
  });

  it("keeps dark mode as a local visual treatment rather than a second tile provider", () => {
    expect(visualBasemapOptions.map((option) => option.id)).toEqual(["standard", "dark", "none"]);
    expect(baseMapRasterPaint("dark")).toMatchObject({
      "raster-brightness-max": 0.38,
      "raster-saturation": -0.78,
    });
    expect(baseMapRasterPaint("standard")).toMatchObject({
      "raster-brightness-max": 1,
      "raster-saturation": 0,
    });
  });

  it("keeps voltage buckets, road classes and source support classes visually distinct", () => {
    const serialized = JSON.stringify(voltageLineColor);
    expect(serialized).toContain("high_110");
    expect(serialized).toContain("#dc2626");
    expect(serialized).toContain("high_220");
    expect(serialized).toContain("#d946ef");
    expect(serialized).toContain("high_400");
    expect(serialized).toContain("#a855f7");
    expect(serialized).toContain("400000");
    expect(POWER_VOLTAGE_TIERS).toHaveLength(6);
    expect(POWER_VOLTAGE_TIERS.find((t) => t.voltage_bucket === "high_400")?.color).toBe("#a855f7");
    expect(JSON.stringify(voltageLineWidth)).toContain("high_400");
    expect(JSON.stringify(voltageLineWidth)).toContain("300000");
    expect(supportStyle("tower")).toEqual({ color: "#f97316", radius: 5 });
    expect(supportStyle("pole")).toEqual({ color: "#cbd5e1", radius: 3 });
  });

  it("keeps voltage labels readable without omitting delivered voltage tiers", () => {
    expect(powerVoltageLabelMinZoom).toEqual({ transmission: 12, medium: 13, low: 15 });
  });

  it("inserts reference rasters below analytical provider vectors", () => {
    expect(
      referenceRasterInsertionPoint([
        "background",
        "basemap:openstreetmap",
        "provider:power-lines",
        "provider:power-assets",
      ]),
    ).toBe("provider:power-lines");
    expect(referenceRasterInsertionPoint(["background", "basemap:openstreetmap"])).toBeUndefined();
  });
});
