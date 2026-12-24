import fs from "node:fs";
import path from "node:path";
import type {
  BakedArtifactEntry,
  BakedManifest,
  CorrectionLog,
  DefectAction,
  DefectEntry,
  DefectSeverity,
} from "./bakedContracts";

// Record<keyof T, true> makes the type checker reject these tables when a field
// is added to or removed from the TypeScript interface, so comparing them with
// the Python source compares the interfaces themselves.
const manifestFields: Record<keyof BakedManifest, true> = {
  schema_version: true,
  dataset_version: true,
  generated_at: true,
  source_sha256: true,
  published_result_count: true,
  waterbodies: true,
  artifacts: true,
};
const artifactFields: Record<keyof BakedArtifactEntry, true> = {
  name: true,
  relative_path: true,
  sha256: true,
  byte_size: true,
  record_count: true,
  content_type: true,
};
const correctionLogFields: Record<keyof CorrectionLog, true> = {
  schema_version: true,
  dataset_version: true,
  source_filename: true,
  source_sha256: true,
  generated_at: true,
  total_defects: true,
  total_affected_records: true,
  entries: true,
};
const defectFields: Record<keyof DefectEntry, true> = {
  defect_id: true,
  title: true,
  sheet: true,
  cell_refs: true,
  severity: true,
  action: true,
  affected_count: true,
  raw_sample: true,
  remediated_sample: true,
  rationale: true,
  requires_bcd_review: true,
};
const severities: Record<DefectSeverity, true> = {
  critical: true,
  high: true,
  medium: true,
  low: true,
};
const actions: Record<DefectAction, true> = {
  repaired: true,
  quarantined: true,
  flagged: true,
  nullified: true,
  extended: true,
  stripped: true,
};

const contractsSource = fs.readFileSync(
  path.join(__dirname, "../../../engine/src/plia_engine/contracts.py"),
  "utf8"
);

function classBody(className: string): string {
  const body = contractsSource.split(`class ${className}(BaseModel):`)[1]?.split(/^class /m)[0];
  if (body === undefined) {
    throw new Error(`${className} is missing from contracts.py`);
  }
  return body;
}

function pythonFields(className: string): string[] {
  return [...classBody(className).matchAll(/^ {4}(\w+): /gm)].map((match) => String(match[1]));
}

function pythonLiteral(className: string, field: string): string[] {
  const values = classBody(className).match(new RegExp(`^ {4}${field}: Literal\\[(.*?)\\]`, "ms"));
  return [...String(values?.[1]).matchAll(/"(\w+)"/g)].map((match) => String(match[1]));
}

describe("baked contracts match the engine models", () => {
  it.each([
    ["BakedManifest", manifestFields],
    ["BakedArtifactEntry", artifactFields],
    ["CorrectionLog", correctionLogFields],
    ["DefectEntry", defectFields],
  ])("%s has the same field names", (className, fields) => {
    expect(Object.keys(fields).sort()).toEqual(pythonFields(className).sort());
  });

  it("allows the same defect severities and actions", () => {
    expect(Object.keys(severities).sort()).toEqual(pythonLiteral("DefectEntry", "severity").sort());
    expect(Object.keys(actions).sort()).toEqual(pythonLiteral("DefectEntry", "action").sort());
  });
});
