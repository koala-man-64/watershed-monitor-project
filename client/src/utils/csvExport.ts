import Papa from "papaparse";

export type CellValue = string | number | boolean | null | undefined;

export interface CsvColumn<Row> {
  header: string;
  value: (row: Row) => CellValue;
}

/**
 * Serializes rows to CSV; null and undefined become empty fields.
 *
 * Text starting with a formula character is escaped because the correction log
 * quotes workbook formulas, which Excel would otherwise run. Numbers, including
 * negative ones, are written unchanged.
 */
export function toCsv<Row>(columns: readonly CsvColumn<Row>[], rows: readonly Row[]): string {
  return Papa.unparse(
    {
      fields: columns.map((column) => column.header),
      data: rows.map((row) => columns.map((column) => column.value(row))),
    },
    { escapeFormulae: true }
  );
}

export function downloadCsv(fileName: string, csv: string): void {
  // Without the byte order mark, Excel misreads units such as µg/L.
  const blob = new Blob(["﻿", csv], { type: "text/csv;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = fileName;
  link.click();
  URL.revokeObjectURL(url);
}
