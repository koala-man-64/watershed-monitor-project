import { downloadCsv, toCsv, type CellValue } from "./csvExport";

interface Sample {
  site: string;
  tp: CellValue;
}

const columns = [
  { header: "Site", value: (row: Sample) => row.site },
  { header: "TP, µg/L", value: (row: Sample) => row.tp },
];

describe("toCsv", () => {
  it("quotes delimiters, keeps numbers exact, and leaves missing values empty", () => {
    const csv = toCsv(columns, [
      { site: 'Stone "Bridge"', tp: 8.509388 },
      { site: "Collison", tp: null },
      { site: "M 665", tp: -1.5 },
      { site: "USGS", tp: 0 },
    ]);

    expect(csv.split("\r\n")).toEqual([
      'Site,"TP, µg/L"',
      '"Stone ""Bridge""",8.509388',
      "Collison,",
      "M 665,-1.5",
      "USGS,0",
    ]);
  });

  it("stops spreadsheets from running quoted workbook formulas", () => {
    const csv = toCsv(columns, [{ site: "=SUM(Q47:Q62)", tp: 1 }]);

    expect(csv.split("\r\n")[1]).toBe(`"'=SUM(Q47:Q62)",1`);
  });

  it("writes the header when there are no rows", () => {
    expect(toCsv(columns, []).trim()).toBe('Site,"TP, µg/L"');
  });
});

describe("downloadCsv", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("downloads a UTF-8 file that Excel recognizes, then frees it", async () => {
    let blob: Blob | undefined;
    let downloaded: { name: string; href: string } | undefined;
    const revokeObjectURL = vi.fn();
    vi.stubGlobal(
      "URL",
      Object.assign(URL, {
        createObjectURL: (value: Blob) => {
          blob = value;
          return "blob:csv";
        },
        revokeObjectURL,
      })
    );
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (
      this: HTMLAnchorElement
    ) {
      downloaded = { name: this.download, href: this.href };
    });

    downloadCsv("samples.csv", "µg/L");

    expect(downloaded).toEqual({ name: "samples.csv", href: "blob:csv" });
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:csv");
    const bytes = new Uint8Array(await blob!.arrayBuffer());
    expect([...bytes]).toEqual([0xef, 0xbb, 0xbf, 0xc2, 0xb5, 0x67, 0x2f, 0x4c]);
  });
});
