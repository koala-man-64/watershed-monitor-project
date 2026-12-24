import type { BakedArtifactEntry, BakedManifest } from "./bakedContracts";

export const BAKED_BASE_PATH = "/baked/";
export const BAKED_MANIFEST_URL = `${BAKED_BASE_PATH}manifest.json`;

export interface BakedLoadOptions {
  fetchImpl?: typeof fetch;
  signal?: AbortSignal;
}

export class BakedDataError extends Error {
  readonly url: string;
  /** HTTP status, when the server answered with an error. */
  readonly status: number | undefined;

  constructor(message: string, url: string, options: { status?: number; cause?: unknown } = {}) {
    super(message, { cause: options.cause });
    this.name = "BakedDataError";
    this.url = url;
    this.status = options.status;
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isArtifactEntry(value: unknown): value is BakedArtifactEntry {
  return (
    isRecord(value) &&
    typeof value.name === "string" &&
    typeof value.relative_path === "string" &&
    typeof value.sha256 === "string" &&
    typeof value.byte_size === "number" &&
    typeof value.content_type === "string"
  );
}

function isManifest(value: unknown): value is BakedManifest {
  return (
    isRecord(value) &&
    typeof value.schema_version === "string" &&
    typeof value.dataset_version === "string" &&
    typeof value.generated_at === "string" &&
    typeof value.source_sha256 === "string" &&
    typeof value.published_result_count === "number" &&
    Array.isArray(value.waterbodies) &&
    Array.isArray(value.artifacts) &&
    value.artifacts.every(isArtifactEntry)
  );
}

async function fetchJson(
  url: string,
  init: RequestInit,
  fetchImpl: typeof fetch
): Promise<unknown> {
  const response = await fetchImpl(url, init);
  if (!response.ok) {
    throw new BakedDataError(`HTTP ${response.status} for ${url}`, url, {
      status: response.status,
    });
  }

  const text = await response.text();
  try {
    return JSON.parse(text);
  } catch (cause) {
    // Typically an HTML page from a single-page-app fallback served with a 200.
    throw new BakedDataError(`${url} is not valid JSON`, url, { cause });
  }
}

/**
 * Loads the manifest, revalidating with the server every time.
 *
 * The manifest is the only baked file whose name stays the same between bakes.
 * Neither it nor the artifacts go through utils/csvCache, which can serve a copy
 * from localStorage for 24 hours without asking the server.
 */
export async function loadManifest({
  fetchImpl = globalThis.fetch,
  signal,
}: BakedLoadOptions = {}): Promise<BakedManifest> {
  const manifest = await fetchJson(BAKED_MANIFEST_URL, { cache: "no-cache", signal }, fetchImpl);
  if (!isManifest(manifest)) {
    throw new BakedDataError(
      `${BAKED_MANIFEST_URL} does not match the baked manifest contract`,
      BAKED_MANIFEST_URL
    );
  }
  return manifest;
}

/** Resolves relative_path below /baked/ and rejects anything that escapes it. */
export function artifactUrl(entry: BakedArtifactEntry): string {
  const base = new URL(BAKED_BASE_PATH, "https://baked.invalid");
  const resolved = new URL(entry.relative_path, base);
  if (resolved.origin !== base.origin || !resolved.pathname.startsWith(BAKED_BASE_PATH)) {
    throw new BakedDataError(
      `Artifact "${entry.name}" points outside ${BAKED_BASE_PATH}: ${entry.relative_path}`,
      entry.relative_path
    );
  }
  return resolved.pathname;
}

/**
 * Loads one JSON artifact by its manifest name. The manifest also lists CSV
 * downloads; link to those with artifactUrl().
 *
 * Artifact names contain a content hash, so the browser may cache them
 * indefinitely. A 404 means the manifest predates the current deployment:
 * load the manifest again.
 */
export async function loadArtifact<T>(
  manifest: BakedManifest,
  name: string,
  { fetchImpl = globalThis.fetch, signal }: BakedLoadOptions = {}
): Promise<T> {
  const entry = manifest.artifacts.find((artifact) => artifact.name === name);
  if (!entry) {
    throw new BakedDataError(`The baked manifest has no artifact "${name}"`, BAKED_MANIFEST_URL);
  }
  const url = artifactUrl(entry);
  if (entry.content_type !== "application/json") {
    throw new BakedDataError(`Artifact "${name}" is ${entry.content_type}, not JSON`, url);
  }
  return (await fetchJson(url, { signal }, fetchImpl)) as T;
}
