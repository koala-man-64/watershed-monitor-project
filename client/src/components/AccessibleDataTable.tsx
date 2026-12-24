import { useId, useMemo, useState, type ReactNode } from "react";
import { downloadCsv, toCsv, type CellValue, type CsvColumn } from "../utils/csvExport";
import "./AccessibleDataTable.css";

export type SortDirection = "ascending" | "descending";

export interface DataTableColumn<Row> extends CsvColumn<Row> {
  id: string;
  /** Custom display. Sorting and CSV export always use `value`. */
  render?: (row: Row) => ReactNode;
  sortable?: boolean;
  align?: "start" | "end";
  /** Marks the cells that name their row, such as the site or date. */
  rowHeader?: boolean;
}

export interface DataTableSort {
  columnId: string;
  direction: SortDirection;
}

export interface AccessibleDataTableProps<Row> {
  caption: string;
  columns: readonly DataTableColumn<Row>[];
  rows: readonly Row[];
  getRowKey: (row: Row, index: number) => string | number;
  initialSort?: DataTableSort;
  /** Shows a download button that saves the rows in their current order. */
  csvFileName?: string;
  emptyMessage?: string;
}

const collator = new Intl.Collator("en", { numeric: true, sensitivity: "base" });

function isMissing(value: CellValue): value is null | undefined | "" {
  return value === null || value === undefined || value === "" || Number.isNaN(value);
}

function compareValues(left: CellValue, right: CellValue): number {
  if (typeof left === "number" && typeof right === "number") {
    return left - right;
  }
  return collator.compare(String(left), String(right));
}

function sortRows<Row>(
  rows: readonly Row[],
  columns: readonly DataTableColumn<Row>[],
  sort: DataTableSort | undefined
): readonly Row[] {
  const column = columns.find(({ id }) => id === sort?.columnId);
  if (!sort || !column) {
    return rows;
  }

  const sign = sort.direction === "ascending" ? 1 : -1;
  return [...rows].sort((leftRow, rightRow) => {
    const left = column.value(leftRow);
    const right = column.value(rightRow);
    // Missing measurements stay at the end in both directions.
    if (isMissing(left) || isMissing(right)) {
      return Number(isMissing(left)) - Number(isMissing(right));
    }
    return sign * compareValues(left, right);
  });
}

function CellContent({ value }: { value: CellValue }) {
  if (isMissing(value)) {
    return (
      <>
        <span aria-hidden="true">—</span>
        <span className="data-table-hidden">No data</span>
      </>
    );
  }
  return String(value);
}

export default function AccessibleDataTable<Row>({
  caption,
  columns,
  rows,
  getRowKey,
  initialSort,
  csvFileName,
  emptyMessage = "No data available.",
}: AccessibleDataTableProps<Row>) {
  const captionId = useId();
  const [sort, setSort] = useState(initialSort);
  const [announcement, setAnnouncement] = useState("");
  const sortedRows = useMemo(() => sortRows(rows, columns, sort), [rows, columns, sort]);

  const toggleSort = (column: DataTableColumn<Row>) => {
    const direction: SortDirection =
      sort?.columnId === column.id && sort.direction === "ascending" ? "descending" : "ascending";
    setSort({ columnId: column.id, direction });
    setAnnouncement(`Sorted by ${column.header}, ${direction}.`);
  };

  return (
    <div className="data-table">
      {csvFileName && (
        <button
          type="button"
          className="data-table-download"
          onClick={() => downloadCsv(csvFileName, toCsv(columns, sortedRows))}
        >
          Download CSV<span className="data-table-hidden">: {caption}</span>
        </button>
      )}

      {/* Focusable so that keyboard users can scroll a table wider than the page. */}
      <div className="data-table-scroll" role="region" aria-labelledby={captionId} tabIndex={0}>
        <table>
          <caption id={captionId}>{caption}</caption>
          <thead>
            <tr>
              {columns.map((column) => {
                const direction = sort?.columnId === column.id ? sort.direction : undefined;
                const alignClass = column.align === "end" ? "data-table-end" : undefined;
                if (column.sortable === false) {
                  return (
                    <th key={column.id} scope="col" className={alignClass}>
                      {column.header}
                    </th>
                  );
                }
                return (
                  <th
                    key={column.id}
                    scope="col"
                    className={alignClass}
                    aria-sort={direction ?? "none"}
                  >
                    <button type="button" onClick={() => toggleSort(column)}>
                      {column.header}
                      <span aria-hidden="true" className="data-table-sort-icon">
                        {direction ? (direction === "ascending" ? "▲" : "▼") : "⇅"}
                      </span>
                    </button>
                  </th>
                );
              })}
            </tr>
          </thead>
          <tbody>
            {sortedRows.length === 0 && (
              <tr>
                <td colSpan={columns.length}>{emptyMessage}</td>
              </tr>
            )}
            {sortedRows.map((row, index) => (
              <tr key={getRowKey(row, index)}>
                {columns.map((column) => {
                  const content = column.render?.(row) ?? <CellContent value={column.value(row)} />;
                  const alignClass = column.align === "end" ? "data-table-end" : undefined;
                  return column.rowHeader ? (
                    <th key={column.id} scope="row" className={alignClass}>
                      {content}
                    </th>
                  ) : (
                    <td key={column.id} className={alignClass}>
                      {content}
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {/* Screen readers do not reliably announce aria-sort changes. */}
      <p className="data-table-hidden" role="status">
        {announcement}
      </p>
    </div>
  );
}
