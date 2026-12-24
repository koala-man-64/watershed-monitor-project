import type { BakedArtifactEntry, BakedManifest } from "./bakedContracts";
import { artifactUrl, BakedDataError, loadArtifact, loadManifest } from "./bakedLoader";

const artifact: BakedArtifactEntry = {
  name: "summary_latest",
  relative_path: "assets/summary_latest.0f3c9a1b.json",
  sha256: "b".repeat(64),
  byte_size: 5120,
  record_count: null,
  content_type: "application/json",
};

const manifest: BakedManifest = {
  schema_version: "1.0.0",
  dataset_version: "2026-12-10",
  generated_at: "2026-12-10T15:00:00Z",
  source_sha256: "a".repeat(64),
  published_result_count: 4210,
  waterbodies: [{ id: "big-platte-lake", name: "Big Platte Lake" }],
  artifacts: [artifact],
};

const summary = { dataset_version: "2026-12-10", waterbodies: [] };

function fetchReturning(body: unknown, status = 200) {
  const text = typeof body === "string" ? body : JSON.stringify(body);
  return vi.fn<typeof fetch>(async () => new Response(text, { status }));
}

describe("loadManifest", () => {
  it("revalidates the manifest with the server on every load", async () => {
    const fetchImpl = fetchReturning(manifest);

    await expect(loadManifest({ fetchImpl })).resolves.toEqual(manifest);
    await loadManifest({ fetchImpl });

    expect(fetchImpl).toHaveBeenCalledTimes(2);
    expect(fetchImpl).toHaveBeenLastCalledWith(
      "/baked/manifest.json",
      expect.objectContaining({ cache: "no-cache" })
    );
  });

  it("accepts fields the client does not know yet", async () => {
    const extended = { ...manifest, bake_host: "ci" };

    await expect(loadManifest({ fetchImpl: fetchReturning(extended) })).resolves.toEqual(extended);
  });

  it("reports the HTTP status when the request fails", async () => {
    await expect(loadManifest({ fetchImpl: fetchReturning("missing", 404) })).rejects.toMatchObject({
      name: "BakedDataError",
      status: 404,
      url: "/baked/manifest.json",
    });
  });

  it("rejects an HTML page served in place of the manifest", async () => {
    await expect(
      loadManifest({ fetchImpl: fetchReturning("<!doctype html><title>App</title>") })
    ).rejects.toThrow("/baked/manifest.json is not valid JSON");
  });

  it.each([
    ["a missing artifacts list", { ...manifest, artifacts: undefined }],
    ["an artifact without a path", { ...manifest, artifacts: [{ name: "summary_latest" }] }],
    ["a non-object body", []],
  ])("rejects %s", async (_label, body) => {
    await expect(loadManifest({ fetchImpl: fetchReturning(body) })).rejects.toThrow(
      "does not match the baked manifest contract"
    );
  });
});

describe("artifactUrl", () => {
  it("resolves relative_path below /baked/", () => {
    expect(artifactUrl(artifact)).toBe("/baked/assets/summary_latest.0f3c9a1b.json");
  });

  it.each([
    "../data/info.csv",
    "/data/info.csv",
    "//example.com/x.json",
    "https://example.com/x.json",
  ])("rejects %s", (relative_path) => {
    expect(() => artifactUrl({ ...artifact, relative_path })).toThrow(BakedDataError);
  });
});

describe("loadArtifact", () => {
  it("loads the content-hashed file and leaves HTTP caching to the browser", async () => {
    const fetchImpl = fetchReturning(summary);

    await expect(
      loadArtifact<typeof summary>(manifest, "summary_latest", { fetchImpl })
    ).resolves.toEqual(summary);

    expect(fetchImpl).toHaveBeenCalledWith("/baked/assets/summary_latest.0f3c9a1b.json", {
      signal: undefined,
    });
  });

  it("follows the manifest to a new file as soon as the data is rebaked", async () => {
    window.localStorage.clear();
    const fetchImpl = fetchReturning(summary);
    const rebaked = {
      ...manifest,
      artifacts: [{ ...artifact, relative_path: "assets/summary_latest.77aa12de.json" }],
    };

    await loadArtifact(manifest, "summary_latest", { fetchImpl });
    await loadArtifact(rebaked, "summary_latest", { fetchImpl });

    expect(fetchImpl.mock.calls.map(([url]) => url)).toEqual([
      "/baked/assets/summary_latest.0f3c9a1b.json",
      "/baked/assets/summary_latest.77aa12de.json",
    ]);
    expect(window.localStorage).toHaveLength(0);
  });

  it("names the artifact that the manifest does not list", async () => {
    const fetchImpl = fetchReturning({});

    await expect(loadArtifact(manifest, "lake_probe", { fetchImpl })).rejects.toThrow(
      'The baked manifest has no artifact "lake_probe"'
    );
    expect(fetchImpl).not.toHaveBeenCalled();
  });

  it("refuses a CSV download instead of parsing it as JSON", async () => {
    const fetchImpl = fetchReturning("site,value");
    const csv = { ...artifact, content_type: "text/csv" };

    await expect(
      loadArtifact({ ...manifest, artifacts: [csv] }, "summary_latest", { fetchImpl })
    ).rejects.toThrow('Artifact "summary_latest" is text/csv, not JSON');
    expect(fetchImpl).not.toHaveBeenCalled();
  });

  it("passes the abort signal to fetch", async () => {
    const fetchImpl = fetchReturning(summary);
    const { signal } = new AbortController();

    await loadArtifact(manifest, "summary_latest", { fetchImpl, signal });

    expect(fetchImpl.mock.calls[0]?.[1]?.signal).toBe(signal);
  });
});
