import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { downloadCsv } from "../utils/csvExport";
import AccessibleDataTable, { type DataTableColumn } from "./AccessibleDataTable";

vi.mock("../utils/csvExport", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../utils/csvExport")>()),
  downloadCsv: vi.fn(),
}));

interface Sample {
  site: string;
  tp: number | null;
  review: boolean;
}

const rows: Sample[] = [
  { site: "Site 10", tp: 9.5, review: false },
  { site: "Site 2", tp: null, review: true },
  { site: "Site 1", tp: 100, review: false },
];

const columns: DataTableColumn<Sample>[] = [
  { id: "site", header: "Site", value: (row) => row.site, rowHeader: true },
  { id: "tp", header: "TP (µg/L)", value: (row) => row.tp, align: "end" },
  {
    id: "review",
    header: "Review",
    value: (row) => row.review,
    render: (row) => (row.review ? "Needs review" : "Done"),
    sortable: false,
  },
];

function renderTable(props: Partial<Parameters<typeof AccessibleDataTable<Sample>>[0]> = {}) {
  return render(
    <AccessibleDataTable
      caption="Total phosphorus by site"
      columns={columns}
      rows={rows}
      getRowKey={(row) => row.site}
      {...props}
    />
  );
}

const siteOrder = () => screen.queryAllByRole("rowheader").map((cell) => cell.textContent);
const header = (name: string) => screen.getByRole("columnheader", { name });

describe("AccessibleDataTable", () => {
  it("names the table and scopes its headers", () => {
    renderTable();

    const table = screen.getByRole("table", { name: "Total phosphorus by site" });
    expect(table.querySelector("caption")).toHaveTextContent("Total phosphorus by site");
    within(table)
      .getAllByRole("columnheader")
      .forEach((cell) => expect(cell).toHaveAttribute("scope", "col"));
    within(table)
      .getAllByRole("rowheader")
      .forEach((cell) => expect(cell).toHaveAttribute("scope", "row"));
  });

  it("keeps the given row order until a sort is chosen", () => {
    renderTable();

    expect(siteOrder()).toEqual(["Site 10", "Site 2", "Site 1"]);
    expect(header("Site")).toHaveAttribute("aria-sort", "none");
    expect(header("Review")).not.toHaveAttribute("aria-sort");
    expect(within(header("Review")).queryByRole("button")).not.toBeInTheDocument();
  });

  it("sorts numbers by value and keeps missing values last in both directions", async () => {
    const user = userEvent.setup();
    renderTable();
    const sortButton = screen.getByRole("button", { name: "TP (µg/L)" });

    await user.click(sortButton);
    expect(siteOrder()).toEqual(["Site 10", "Site 1", "Site 2"]);
    expect(header("TP (µg/L)")).toHaveAttribute("aria-sort", "ascending");

    await user.click(sortButton);
    expect(siteOrder()).toEqual(["Site 1", "Site 10", "Site 2"]);
    expect(header("TP (µg/L)")).toHaveAttribute("aria-sort", "descending");
  });

  it("sorts with the keyboard, keeps focus, and announces the change", async () => {
    const user = userEvent.setup();
    renderTable();

    await user.tab();
    expect(screen.getByRole("region", { name: "Total phosphorus by site" })).toHaveFocus();
    await user.tab();
    const sortButton = screen.getByRole("button", { name: "Site" });
    expect(sortButton).toHaveFocus();

    await user.keyboard("{Enter}");
    expect(siteOrder()).toEqual(["Site 1", "Site 2", "Site 10"]);
    expect(screen.getByRole("status")).toHaveTextContent("Sorted by Site, ascending.");

    await user.keyboard(" ");
    expect(siteOrder()).toEqual(["Site 10", "Site 2", "Site 1"]);
    expect(screen.getByRole("status")).toHaveTextContent("Sorted by Site, descending.");
    expect(sortButton).toHaveFocus();
  });

  it("marks only the sorted column and does not change the caller's rows", async () => {
    const user = userEvent.setup();
    const original = [...rows];
    renderTable({ initialSort: { columnId: "tp", direction: "descending" } });
    expect(header("TP (µg/L)")).toHaveAttribute("aria-sort", "descending");

    await user.click(screen.getByRole("button", { name: "Site" }));

    expect(header("Site")).toHaveAttribute("aria-sort", "ascending");
    expect(header("TP (µg/L)")).toHaveAttribute("aria-sort", "none");
    expect(rows).toEqual(original);
  });

  it("reads missing values as no data and uses custom cell content", () => {
    renderTable();

    const cells = within(screen.getByRole("row", { name: /Site 2/ })).getAllByRole("cell");
    expect(cells[0]).toHaveTextContent("No data");
    expect(cells[1]).toHaveTextContent("Needs review");
  });

  it("explains an empty table", () => {
    renderTable({ rows: [], emptyMessage: "No samples match." });

    expect(screen.getByRole("cell", { name: "No samples match." })).toHaveAttribute("colspan", "3");
  });

  it("exports underlying values in the displayed order", async () => {
    const user = userEvent.setup();
    renderTable({ csvFileName: "tp.csv" });

    await user.click(screen.getByRole("button", { name: "TP (µg/L)" }));
    await user.click(
      screen.getByRole("button", { name: "Download CSV: Total phosphorus by site" })
    );

    expect(downloadCsv).toHaveBeenCalledWith(
      "tp.csv",
      ["Site,TP (µg/L),Review", "Site 10,9.5,false", "Site 1,100,false", "Site 2,,true"].join("\r\n")
    );
  });

  it("offers no download without a file name", () => {
    renderTable();

    expect(screen.queryByRole("button", { name: /download/i })).not.toBeInTheDocument();
  });
});
