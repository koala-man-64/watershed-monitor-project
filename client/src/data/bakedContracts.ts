/**
 * JSON shapes written by the engine's static bake.
 *
 * Names and nullability mirror engine/src/plia_engine/contracts.py, and
 * bakedContracts.test.ts fails when the two drift apart. The engine models
 * allow extra fields, so readers must ignore names they do not know.
 */

export type DefectSeverity = "critical" | "high" | "medium" | "low";

export type DefectAction =
  | "repaired"
  | "quarantined"
  | "flagged"
  | "nullified"
  | "extended"
  | "stripped";

export interface DefectEntry {
  defect_id: string;
  title: string;
  sheet: string;
  cell_refs: string[];
  severity: DefectSeverity;
  action: DefectAction;
  affected_count: number;
  raw_sample: string;
  remediated_sample: string;
  rationale: string;
  requires_bcd_review: boolean;
}

/**
 * The engine's remediation log for one workbook. The public correction_log
 * artifact nests these entries in a wider document, so it is not this type.
 */
export interface CorrectionLog {
  schema_version: string;
  dataset_version: string;
  source_filename: string;
  source_sha256: string;
  /** ISO 8601 timestamp. */
  generated_at: string;
  total_defects: number;
  total_affected_records: number;
  entries: DefectEntry[];
}

export interface BakedArtifactEntry {
  name: string;
  /** Path below /baked/, for example "assets/lake_chemistry.<hash>.json". */
  relative_path: string;
  sha256: string;
  byte_size: number;
  record_count: number | null;
  content_type: string;
}

export interface BakedManifest {
  schema_version: string;
  dataset_version: string;
  /** ISO 8601 timestamp. */
  generated_at: string;
  source_sha256: string;
  published_result_count: number;
  waterbodies: Record<string, unknown>[];
  artifacts: BakedArtifactEntry[];
}
