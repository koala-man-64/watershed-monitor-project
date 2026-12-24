async function loadModuleWithEnv(overrides = {}) {
  vi.resetModules();
  Object.entries(overrides).forEach(([name, value]) => vi.stubEnv(name, value));
  return import("./dataSources");
}

describe("dataSources", () => {
  it("builds static data URLs", async () => {
    const { buildDataUrl } = await loadModuleWithEnv();

    expect(buildDataUrl("locations.csv")).toBe("/data/locations.csv");
    expect(buildDataUrl("NWMIWS Site Data.csv")).toBe(
      "/data/NWMIWS%20Site%20Data.csv"
    );
  });

  it("uses the default cache revalidation window when env is missing", async () => {
    const { DEFAULT_DATA_REVALIDATE_AFTER_MS } = await loadModuleWithEnv({
      VITE_PUBLIC_DATA_REVALIDATE_AFTER_MS: "",
    });

    expect(DEFAULT_DATA_REVALIDATE_AFTER_MS).toBe(86400000);
  });

  it("points at the shipped CSV files when env is missing", async () => {
    const { DATA_BLOBS } = await loadModuleWithEnv();

    expect(DATA_BLOBS).toEqual({
      main: "NWMIWS_Site_Data.csv",
      info: "info.csv",
      locations: "locations.csv",
    });
  });

  it("applies VITE_* overrides", async () => {
    const { DATA_BLOBS, DEFAULT_DATA_REVALIDATE_AFTER_MS } = await loadModuleWithEnv({
      VITE_PUBLIC_DATA_REVALIDATE_AFTER_MS: "60000",
      VITE_PRIMARY_DATA_BLOB: "main-v2.csv",
      VITE_INFO_DATA_BLOB: "info-v2.csv",
      VITE_LOCATIONS_DATA_BLOB: "locations-v2.csv",
    });

    expect(DEFAULT_DATA_REVALIDATE_AFTER_MS).toBe(60000);
    expect(DATA_BLOBS).toEqual({
      main: "main-v2.csv",
      info: "info-v2.csv",
      locations: "locations-v2.csv",
    });
  });
});
