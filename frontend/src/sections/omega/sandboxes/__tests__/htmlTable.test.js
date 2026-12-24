import { describe, expect, it } from "vitest";

import { TABLE_COLUMNS, TABLE_ROWS, tableOf } from "../lib/htmlTable";

const textsOf = (table) =>
  table.rows.map((row) => row.map(({ text }) => text).join("|"));
const cells = (count, tag = "td") =>
  Array.from({ length: count }, (_, n) => `<${tag}>${n}</${tag}>`).join("");

describe("the table in the HTML of a result", () => {
  it("reads what pandas writes", () => {
    const table = tableOf(`<div>
<style scoped>
    .dataframe tbody tr th { vertical-align: top; }
</style>
<table border="1" class="dataframe">
  <thead>
    <tr><th></th><th colspan="2" halign="left">sales</th></tr>
    <tr style="text-align: right;"><th>shop</th><th>min</th><th>max</th></tr>
  </thead>
  <tbody>
    <tr><th rowspan="2" valign="top">North &amp; East</th><td>1</td><td>&lt;5</td></tr>
    <tr><td>2</td><td>NaN</td></tr>
  </tbody>
</table>
<p>2 rows × 2 columns</p>
</div>`);
    expect(textsOf(table)).toEqual([
      "|sales",
      "shop|min|max",
      "North & East|1|<5",
      "2|NaN",
    ]);
    expect(table.rows[0][1]).toMatchObject({ head: true, span: 2, down: 1 });
    expect(table.rows[2][0]).toMatchObject({ head: true, span: 1, down: 2 });
    expect(table.caption).toBe("2 rows × 2 columns");
    expect(table.more).toBe(0);
  });

  it("reads what a pandas style, polars and great_tables write", () => {
    const styled = tableOf(`<style type="text/css">
#T_1_row0_col0 { color: red; }
</style>
<table id="T_1">
  <caption>Sales <b>per day</b></caption>
  <thead><tr><th class="blank level0" >&nbsp;</th><th id="T_1_level0_col0" class="col_heading" >day</th></tr></thead>
  <tbody><tr><th id="T_1_level0_row0" class="row_heading" >0</th><td id="T_1_row0_col0" class="data" >Mon</td></tr></tbody>
</table>`);
    expect(textsOf(styled)).toEqual(["|day", "0|Mon"]);
    expect(styled.caption).toBe("Sales per day");

    const polars =
      tableOf(`<div><style>.dataframe > thead > tr { text-align: right; }</style>
<small>shape: (1, 2)</small><table border="1" class="dataframe"><thead><tr><th>day</th><th>n</th></tr><tr><td>str</td><td>i64</td></tr></thead><tbody><tr><td>&quot;Mon&quot;</td><td>12</td></tr></tbody></table></div>`);
    expect(textsOf(polars)).toEqual(["day|n", "str|i64", '"Mon"|12']);
    expect(polars.caption).toBe("shape: (1, 2)");

    const great = tableOf(`<div id="abc" style="padding: 0px;">
<style>#abc table { }</style>
<table class="gt_table" data-quarto-disable-processing="false">
<thead>
  <tr class="gt_heading"><td colspan="2" class="gt_heading gt_title">Shops</td></tr>
<tr class="gt_col_headings"><th scope="col" id="day">day</th><th scope="col">n</th></tr>
</thead>
<tbody class="gt_table_body"><tr><td>Mon<br>Tue</td><td>$1,200.00</td></tr></tbody>
</table>
</div>`);
    expect(textsOf(great)).toEqual(["Shops", "day|n", "Mon Tue|$1,200.00"]);
  });

  it("reads tags that are left open, comments and a > in quotes", () => {
    expect(
      textsOf(
        tableOf(
          `<!-- <table> --><TABLE><TR><TH title="a > b" >day<TH title='c > d'>n<TR><TD>Mon<TD>1 < 2</TABLE>`,
        ),
      ),
    ).toEqual(["day|n", "Mon|1 < 2"]);
  });

  it("is null for what isn't just one table", () => {
    const table = "<table><tr><th>C</th></tr><tr><td>3</td></tr></table>";
    for (const html of [
      undefined,
      "",
      "<p>no table</p>",
      "<!-- <table> -->",
      "<table></table>",
      "<table><tr><td>one row</td></tr></table>",
      "<table><tr></tr><tr></tr></table>",
      `<b>Model</b>${table}`,
      `${table}${table}`,
      `<table><tr><td>1</td></tr><tr><td>${table}</td></tr></table>`,
      `${table}<div class="cut`,
      `${table}<style>cut`,
      `${table}<!-- cut`,
      `<table><tr><td>&#1;</td></tr><tr><td>&amp;</td></tr></table>`,
    ])
      expect(tableOf(html)).toBeNull();
    expect(tableOf(table)).not.toBeNull();
  });

  it("reads the first rows and counts the others", () => {
    const table = tableOf(
      `<table>${"<tr><td>1".repeat(TABLE_ROWS)}${"<tr>".repeat(30)}</table>`,
    );
    expect(table.rows).toHaveLength(TABLE_ROWS);
    expect(table.more).toBe(30);
  });

  it.each([
    ["colspan", " "],
    ["rowspan", " "],
    ["colspan", "\n"],
    ["rowspan", "\n"],
  ])("reads a long %s in no time (%j)", (name, blank) => {
    const table = `<table><tr><td>1</td></tr><tr><td ${name}=${blank.repeat(100_000)}>2</td></tr></table>`;
    const from = performance.now();
    expect(tableOf(table).rows).toHaveLength(2);
    expect(performance.now() - from).toBeLessThan(1000);
  });

  it("is null for a table with more columns than are shown", () => {
    const rows = (count) =>
      `<table><tr>${cells(count, "th")}</tr><tr>${cells(count)}</tr></table>`;
    expect(tableOf(rows(TABLE_COLUMNS)).rows[1]).toHaveLength(TABLE_COLUMNS);
    expect(tableOf(rows(TABLE_COLUMNS + 1))).toBeNull();
    // A cell that reaches down from above takes a column too.
    expect(
      tableOf(
        `<table><tr><td rowspan="2">a</td></tr><tr>${cells(TABLE_COLUMNS)}</tr></table>`,
      ),
    ).toBeNull();
  });

  it("lets no cell cover more columns or rows than are shown", () => {
    const table = tableOf(
      `<table><thead><tr><th>a</th><th colspan="900">b</th></tr></thead>
       <tbody><tr><td rowspan="900" colspan=2>c</td></tr><tr></tr><tr></tr></tbody>
       <tfoot><tr><td colspan="0" rowspan="none">d</td></tr></tfoot></table>`,
    );
    expect(
      table.rows.map((row) => row.map(({ span, down }) => [span, down])),
    ).toEqual([
      [
        [1, 1],
        [TABLE_COLUMNS - 1, 1],
      ],
      [[2, 3]],
      [],
      [],
      [[1, 1]],
    ]);
    // However the numbers are written.
    const spans = tableOf(
      `<table><tr><td colspan = " 2 " rowspan='2'>a<td COLSPAN=\n3>b<tr><td colspan="x">c</table>`,
    ).rows.map((row) => row.map(({ span, down }) => [span, down]));
    expect(spans).toEqual([
      [
        [2, 2],
        [3, 1],
      ],
      [[1, 1]],
    ]);
    // Rows that are left out can't be covered.
    const long = tableOf(
      `<table>${"<tr><td>1".repeat(99)}<tr><td rowspan="9">2${"<tr>".repeat(20)}</table>`,
    );
    expect(long.rows[99][0].down).toBe(1);
  });
});
