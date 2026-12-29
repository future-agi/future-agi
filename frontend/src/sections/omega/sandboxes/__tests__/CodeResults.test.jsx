import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import CodeInterpreterPanel from "../detail/CodeInterpreterPanel";
import CodeResult from "../detail/CodeResult";
import { CAPS, renderSandboxes, sandboxView } from "./helpers";

const PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk";
// What a sandbox sends of a JPEG of 1 × 1 pixels, up to its size.
const JPEG = btoa(
  "\xff\xd8\xff\xe0\x00\x04ab\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01",
);

/** The start of a PNG that says it is this large. */
const pngOf = (width, height) =>
  btoa(
    `\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR${[width, height]
      .flatMap((side) => [side >> 24, side >> 16, side >> 8, side])
      .map((byte) => String.fromCharCode(byte & 255))
      .join("")}\x08\x06\x00\x00\x00`,
  );

/** Runs one Python cell that gives these results, as the sandbox sends them. */
async function runCell(...results) {
  const api = {
    runCode: vi.fn(async () => ({
      stdout: "",
      stderr: "",
      results,
      exitCode: 0,
      durationMs: 20,
      executionCount: 4,
    })),
  };
  const view = renderSandboxes(
    <CodeInterpreterPanel sandbox={sandboxView()} caps={CAPS} />,
    { api },
  );
  fireEvent.click(screen.getByTestId("code-interpreter-run"));
  await screen.findByText("exit 0");
  return view;
}

describe("the results of a Python cell", () => {
  it("shows charts as pictures with a download", async () => {
    await runCell(
      { text: "<Figure size 640x480 with 1 Axes>", png: `${PNG}\n` },
      { jpeg: JPEG },
    );
    const [first, second] = screen.getAllByTestId("code-cell-image");
    expect(first).toHaveAttribute("src", `data:image/png;base64,${PNG}`);
    expect(first).toHaveAttribute("alt", "<Figure size 640x480 with 1 Axes>");
    expect(second).toHaveAttribute("src", `data:image/jpeg;base64,${JPEG}`);
    expect(
      screen
        .getAllByTestId("code-cell-download")
        .map((link) => link.getAttribute("download")),
    ).toEqual(["chart-4-1.png", "chart-4-2.jpg"]);
  });

  it("shows an SVG only as the source of a picture, never as part of the page", async () => {
    const { container } = await runCell({
      svg: '<svg xmlns="http://www.w3.org/2000/svg" class="theirs"><script>window.hit = 1</script></svg>',
    });
    fireEvent.click(screen.getByRole("button", { name: "Draw this picture" }));
    expect(screen.getByTestId("code-cell-image").getAttribute("src")).toMatch(
      /^data:image\/svg\+xml/,
    );
    expect(container.querySelector(".theirs, script")).toBeNull();
    expect(window.hit).toBeUndefined();
  });

  it("shows a table from its text alone", async () => {
    const { container } = await runCell({
      isMainResult: true,
      text: "   day  sales\n0  Mon     12",
      html: '<style>td{}</style><table class="theirs"><thead><tr><th></th><th>day</th><th>sales</th></tr></thead><tbody><tr><th>0</th><td><img src="x" onerror="window.hit = 1">Mon</td><td>12</td></tr></tbody></table><p>1 rows × 2 columns</p>',
    });
    const table = screen.getByTestId("code-cell-table");
    expect(within(table).getByRole("cell", { name: "Mon" })).toBeVisible();
    expect(
      within(table).getByRole("columnheader", { name: "sales" }),
    ).toBeVisible();
    expect(screen.getByText("1 rows × 2 columns")).toBeInTheDocument();
    expect(container.querySelector(".theirs, img, style")).toBeNull();
    expect(window.hit).toBeUndefined();
  });

  it("shows other HTML as the text that came with it", async () => {
    const { container } = await runCell({
      text: "<Widget>",
      html: '<div class="theirs">hello</div>',
    });
    expect(screen.getByTestId("code-cell-result")).toHaveTextContent(
      "<Widget>",
    );
    expect(container.querySelector(".theirs")).toBeNull();
  });

  it("says how many rows of a long table are left out", async () => {
    const row = (n) => `<tr><td>${n}</td></tr>`;
    await runCell({
      text: "long",
      html: `<table>${Array.from({ length: 130 }, (_, n) => row(n)).join("")}</table>`,
    });
    expect(screen.getByText("30 more rows not shown")).toBeInTheDocument();
    expect(screen.getAllByRole("row")).toHaveLength(100);
  });

  it("offers the text of a long table, which has all of its rows", async () => {
    const lines = Array.from({ length: 130 }, (_, n) => `line ${n}`);
    await runCell({
      text: lines.join("\n"),
      html: `<table>${lines.map((line) => `<tr><td>${line}</td></tr>`).join("")}</table>`,
    });
    expect(screen.queryByText(/line 129/)).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: "Show all rows as text" }),
    );
    expect(screen.getByTestId("code-cell-result")).toHaveTextContent(
      "line 129",
    );
    fireEvent.click(screen.getByRole("button", { name: "Show as table" }));
    expect(screen.getByTestId("code-cell-table")).toBeVisible();
  });

  it("shows the start of a table with 200,000 rows", async () => {
    await runCell({
      text: "<Table>",
      html: `<table>${"<tr><td>1".repeat(200)}${"<tr>".repeat(199_800)}</table>`,
    });
    expect(screen.getByText("199900 more rows not shown")).toBeInTheDocument();
    expect(screen.getAllByRole("row")).toHaveLength(100);
    // The name of the object is no replacement for the rows.
    expect(screen.queryByTestId("code-cell-as-text")).toBeNull();
  }, 60_000);

  it("shows HTML that is more than one table as its text", async () => {
    const table = "<table><tr><th>C</th></tr><tr><td>3</td></tr></table>";
    await runCell(
      { text: "LogisticRegression(C=3)", html: `<b>Model</b>${table}` },
      { text: "two tables", html: `${table}${table}` },
    );
    expect(screen.queryByTestId("code-cell-table")).toBeNull();
    expect(
      screen
        .getAllByTestId("code-cell-result")
        .map((result) => result.textContent),
    ).toEqual(["LogisticRegression(C=3)", "two tables"]);
  });

  it("keeps the caption and the size of a table", async () => {
    const rows = "<tr><th>day</th></tr><tr><td><p>Mon</p></td></tr>";
    await runCell(
      {
        text: "<Styler>",
        html: `<style>td{}</style><table><caption>Sales per day</caption>${rows}</table>`,
      },
      {
        text: "shape",
        html: `<div><style>td{}</style><small>shape: (1, 1)</small><table>${rows}</table></div>`,
      },
    );
    expect(screen.getAllByTestId("code-cell-table")).toHaveLength(2);
    expect(screen.getByText("Sales per day")).toBeInTheDocument();
    expect(screen.getByText("shape: (1, 1)")).toBeInTheDocument();
  });

  it("draws an SVG only when asked for", async () => {
    await runCell({
      text: "<Map of the shops>",
      svg: '<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>',
    });
    expect(screen.queryByTestId("code-cell-image")).toBeNull();
    expect(screen.getByTestId("code-cell-result")).toHaveTextContent(
      "<Map of the shops>",
    );
    expect(screen.getByText(/drawn when you ask for it/)).toBeInTheDocument();
    expect(screen.getByTestId("code-cell-download")).toHaveAttribute(
      "download",
      "chart-4-1.svg",
    );
    fireEvent.click(screen.getByRole("button", { name: "Draw this picture" }));
    expect(screen.getByTestId("code-cell-image")).toHaveAttribute(
      "alt",
      "<Map of the shops>",
    );
    expect(screen.queryByText(/drawn when you ask for it/)).toBeNull();
    // The pressed button is gone; the keyboard goes on from the next one.
    expect(screen.getByTestId("code-cell-download")).toHaveFocus();
  });

  it("asks before it draws a large picture, and offers one that is too much only as a file", async () => {
    await runCell(
      { text: "print", png: pngOf(6000, 4000) },
      { text: "large", png: pngOf(9000, 9000) },
      { text: "too large", png: pngOf(30_000, 30_000) },
      { text: "other", jpeg: btoa("GIF89a, not a JPEG") },
      { text: "cut", png: "AAAAA" },
    );
    expect(
      screen
        .getAllByTestId("code-cell-image")
        .map((image) => image.getAttribute("alt")),
    ).toEqual(["print"]);
    expect(
      screen
        .getAllByTestId("code-cell-result")
        .map((result) => result.textContent),
    ).toEqual(["large", "too large", "other", "cut"]);
    expect(screen.getAllByTestId("code-cell-draw")).toHaveLength(1);
    expect(screen.getAllByText(/can't be shown here/)).toHaveLength(3);
    expect(screen.getAllByTestId("code-cell-download")).toHaveLength(5);
  });

  it("keeps the download of a picture that the browser can't show", async () => {
    await runCell({ text: "<Figure>", png: PNG });
    fireEvent.error(screen.getByTestId("code-cell-image"));
    expect(screen.queryByTestId("code-cell-image")).toBeNull();
    expect(screen.getByTestId("code-cell-result")).toHaveTextContent(
      "<Figure>",
    );
    expect(screen.getByText(/can't show this picture/)).toBeInTheDocument();
    expect(screen.getByTestId("code-cell-download")).toHaveAttribute(
      "href",
      `data:image/png;base64,${PNG}`,
    );
  });

  it("wraps a long line of text and keeps the columns of a table in line", async () => {
    const row = "<tr><td>1</td></tr>";
    await runCell(
      { text: "A long answer. ".repeat(200) },
      { text: "a  b\n".repeat(130), html: `<table>${row.repeat(130)}</table>` },
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Show all rows as text" }),
    );
    const [answer, table] = screen.getAllByTestId("code-cell-result");
    expect(answer).toHaveStyle({ whiteSpace: "pre-wrap" });
    expect(table).toHaveStyle({ whiteSpace: "pre" });
  });

  it("leaves out what a table cell does not show", async () => {
    await runCell({
      html: "<table><tr><td>day</td></tr><tr><td>Mon<script>hit = 1</script></td></tr></table>",
    });
    expect(screen.getByRole("cell", { name: "Mon" })).toBeVisible();
  });

  it("shows a result that can't be read as its text", async () => {
    await runCell(
      {
        text: "<Drawing>",
        svg: '<svg xmlns="http://www.w3.org/2000/svg">\uD800</svg>',
      },
      { svg: '<svg xmlns="http://www.w3.org/2000/svg">\uD800</svg>' },
    );
    expect(screen.queryByTestId("code-cell-draw")).toBeNull();
    expect(screen.getByTestId("code-cell-result")).toHaveTextContent(
      "<Drawing>",
    );
    expect(
      screen.getByText("This result can't be shown here."),
    ).toBeInTheDocument();
  });

  it("says when a result did not fit into the output limit", async () => {
    await runCell(
      { text: "<Figure>", omitted: ["png"] },
      { omitted: ["html", "text"] },
    );
    expect(
      screen.getByText(/picture does not fit into the output limit/),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/result does not fit into the output limit/),
    ).toBeInTheDocument();
  });

  it("offers an interactive chart or map as a file, and runs nothing of it", async () => {
    // As plotly, altair and folium write them.
    const plotly =
      '<div style="height:100%"><script charset="utf-8" src="https://cdn.plot.ly/plotly-4.4.0.min.js"></script><div class="theirs">Größe</div></div>';
    // It asks a notebook for its library, and else loads it itself.
    const altair =
      '<div id="altair-viz-1"></div>\n<script type="text/javascript">window.hit = 1; if (window.define) require(["vega-embed"], draw); else { var s = document.createElement("script"); s.src = "https://cdn.jsdelivr.net/npm/vega@6"; }</script>';
    const map =
      '<div style="width:100%"><span>Make this Notebook Trusted</span><iframe srcdoc="&lt;!DOCTYPE html&gt;&lt;p&gt;map"></iframe></div>';
    const { container } = await runCell(
      { text: "Figure({ 'data': [] })", html: plotly },
      { text: "alt.Chart(...)", html: altair },
      { text: "<folium.folium.Map at 0x7>", html: map },
    );
    expect(screen.getAllByText(/can't show the interactive form/)).toHaveLength(
      3,
    );
    const files = screen.getAllByTestId("code-cell-download");
    expect(files.map((file) => file.getAttribute("download"))).toEqual([
      "chart-4-1.html",
      "chart-4-2.html",
      "chart-4-3.html",
    ]);
    const [type, content] = files[0].getAttribute("href").split(",");
    // A type that a browser saves and never opens as a page.
    expect(type).toBe("data:application/octet-stream");
    expect(decodeURIComponent(content)).toBe(`\uFEFF${plotly}`);
    expect(container.querySelector(".theirs, script, iframe")).toBeNull();
    expect(window.hit).toBeUndefined();
  });

  it("says once how to save a chart that the sandbox does not pass on", async () => {
    // What is left of one bokeh chart, and of a plotly chart after it.
    await runCell(
      {
        html: '<style>.bk-notebook-logo{}</style><div><a class="bk-notebook-logo"></a><span id="e8">Loading BokehJS ...</span></div>',
      },
      { isMainResult: false },
      { html: '\n<div id="ff" data-root-id="p1008"></div>\n' },
      { isMainResult: false },
      { isMainResult: false },
    );
    // Nothing loads here.
    expect(screen.queryByTestId("code-cell-result")).toBeNull();
    expect(screen.getByText(/^This page can't show/)).toHaveTextContent(
      'This page can\'t show this interactive chart. Save it to a file in the code (bokeh: import bokeh.io; bokeh.io.save(chart, "chart.html"), holoviews: hv.save(chart, "chart.html")) and download it from Files.',
    );
    expect(screen.queryByTestId("code-cell-download")).toBeNull();
    expect(screen.queryByText("(no output)")).toBeNull();
  });

  // As plotly 5 and holoviews send them, shortened.
  const PLOTLY_5 =
    '<div>  <div id="9650" class="plotly-graph-div"></div>  <script type="text/javascript">  require(["plotly"], function(Plotly) {  if (document.getElementById("9650")) { Plotly.newPlot("9650", [{"x":["a"],"y":[1]}], {}) }; });  </script>  </div>';
  const HOLOVIEWS = [
    {
      html: '<script type="esms-options">{"shimMode": true}</script><style>*[data-root-id] { color: red; }</style><div id="ebb8" role="alert" hidden></div>',
    },
    {
      html: '<div id=\'bc8a\'>\n  <div id="dc08" data-root-id="bc8a"></div>\n</div>\n<script type="application/javascript">(function(root) { Bokeh.embed.embed_items_notebook({}, []); })(window);</script>',
    },
    {
      html: '<div class="logo-block"><a href="https://holoviews.org"><img src="data:image/png;base64,iVBORw0K"></a><span>ⓘ</span></div>',
    },
    {
      text: ":Curve   [x]   (y)",
      html: '<div id=\'66f6\'>\n  <div id="f162" data-root-id="66f6"></div>\n</div>\n<script type="application/javascript">(function(root) { Bokeh.embed.embed_items_notebook({}, []); })(window);</script>',
    },
  ];

  it("says how to save a chart whose library is not in it, and offers no empty file", async () => {
    // The library itself goes ahead, and is too large to be sent.
    await runCell({ omitted: ["html"] }, { html: PLOTLY_5 });
    expect(screen.getByText(/^This page can't show/)).toHaveTextContent(
      'This page can\'t show this interactive chart. Save it to a file in the code (plotly: fig.write_html("chart.html")) and download it from Files.',
    );
    expect(screen.queryByText(/does not fit/)).toBeNull();
    expect(screen.queryByTestId("code-cell-download")).toBeNull();
    expect(screen.queryByTestId("code-cell-result")).toBeNull();
  });

  it("names both ways to save a chart of which nothing is known", async () => {
    // As plotly 6 sends one.
    await runCell({ isMainResult: true });
    expect(screen.getByText(/^This page can't show/)).toHaveTextContent(
      'for example because it is an interactive chart. Save it to a file in the code (plotly: fig.write_html("chart.html"), bokeh: import bokeh.io; bokeh.io.save(chart, "chart.html"),',
    );
  });

  it("gives a chart that comes in several pieces one note", async () => {
    await runCell(...HOLOVIEWS);
    expect(screen.getByTestId("code-cell-result").textContent).toBe(
      ":Curve   [x]   (y)",
    );
    expect(screen.getByText(/^This page can't show/)).toHaveTextContent(
      'holoviews: hv.save(chart, "chart.html")',
    );
    expect(screen.queryByTestId("code-cell-download")).toBeNull();
  });

  it("does not hide a picture that was too large behind the note of the next chart", async () => {
    await runCell({ omitted: ["png"] }, { html: PLOTLY_5 });
    expect(screen.getByText(/^This picture does not fit/)).toBeVisible();
    expect(screen.getByText(/^This page can't show/)).toBeVisible();
  });

  it("offers nothing for a script that only prepares the notebook", async () => {
    await runCell({
      html: '<script type="text/javascript">window.PlotlyConfig = {}; require.undef("plotly");</script>',
    });
    expect(screen.getByText("(no output)")).toBeInTheDocument();
    expect(screen.queryByTestId("code-cell-download")).toBeNull();
  });

  const FRAME = "<IPython.lib.display.IFrame at 0x7a7661d3e840>";
  const HTML = "<IPython.core.display.HTML object>";
  it.each([
    [
      "a frame",
      FRAME,
      '<iframe\n  width="100%"\n  src="net.html"\n></iframe>',
      "net.html",
    ],
    [
      "a frame without a text",
      undefined,
      '<iframe src="iframe_figures/figure_6.html"></iframe>',
      "iframe_figures/figure_6.html",
    ],
    ["a picture", HTML, '<img src="chart.png">', "chart.png"],
  ])(
    "names the file of the sandbox that %s shows",
    async (_what, text, html, file) => {
      await runCell({ ...(text && { text }), html });
      expect(screen.getByText(/^This page can't show/)).toHaveTextContent(
        `This page can't show ${file}, which this result is made of. It is a file in the sandbox: download it from Files.`,
      );
      expect(screen.queryByTestId("code-cell-result")).toBeNull();
    },
  );

  it("shows the words of HTML instead of the name of its object", async () => {
    await runCell(
      { text: HTML, html: "<h1>Report</h1><p>All 3 checks passed.</p>" },
      { text: "<__main__.Thing object at 0x7a7661d3e840>" },
    );
    expect(
      screen
        .getAllByTestId("code-cell-result")
        .map((result) => result.textContent),
    ).toEqual([
      "Report All 3 checks passed.",
      "<__main__.Thing object at 0x7a7661d3e840>",
    ]);
    expect(screen.queryByText(/can't show/)).toBeNull();
  });

  it("shows a picture that is in the HTML itself", async () => {
    await runCell({
      html: `<img src="data:image/png;base64,${pngOf(20, 10)}">`,
    });
    expect(screen.getByTestId("code-cell-image")).toHaveAttribute(
      "src",
      `data:image/png;base64,${pngOf(20, 10)}`,
    );
    expect(screen.queryByText(/can't show/)).toBeNull();
  });

  it.each([
    ["a drawing", '<svg width="20"><circle r="9"/></svg>'],
    ["a form", '<form><input value="x"></form>'],
    [
      "a sound",
      '<audio controls><source src="data:audio/wav;base64,UklG"> Your browser does not support the audio element.</audio>',
    ],
  ])("never says that there is no output for %s", async (_what, html) => {
    await runCell({ text: HTML, html });
    expect(screen.getByText(/^This page can't show/)).toHaveTextContent(
      "This page can't show this result. Save it to a file in the code and download it from Files.",
    );
    expect(screen.queryByText("(no output)")).toBeNull();
    expect(screen.queryByTestId("code-cell-result")).toBeNull();
  });

  it("does not take words about a library for a chart", async () => {
    await runCell({
      html: "<p>How to use Bokeh.embed and Plotly.newPlot</p>",
    });
    expect(screen.getByTestId("code-cell-result").textContent).toBe(
      "How to use Bokeh.embed and Plotly.newPlot",
    );
    expect(screen.queryByText(/can't show/)).toBeNull();
  });

  it("adds nothing to a model, a table, or words", async () => {
    const table = "<table><tr><th>C</th></tr><tr><td>3</td></tr></table>";
    await runCell(
      {
        text: "LinearRegression()",
        html: `<style></style><div id="sk" class="sk-top-container sk-global">Model${table}</div><script>fold()</script>`,
      },
      { text: "   C\n0  3", html: `<div>${table}</div>` },
      {
        text: "7 rows",
        html: '<p>7 rows, see <a href="more.html">more</a></p>',
      },
    );
    expect(screen.getByTestId("code-cell-table")).toBeVisible();
    expect(
      screen
        .getAllByTestId("code-cell-result")
        .map((result) => result.textContent),
    ).toEqual(["LinearRegression()", "7 rows"]);
    expect(screen.queryByText(/can't show/)).toBeNull();
    expect(screen.queryByTestId("code-cell-download")).toBeNull();
  });

  it("says that only the text of a result fitted into the output limit", async () => {
    await runCell({ text: "Figure({ 'data': [] })", omitted: ["html"] });
    expect(
      screen.getByText(/^Only the text of this result fits/),
    ).toBeVisible();
  });

  it("says that there is no output when a result has nothing to show", async () => {
    await runCell(null, "", { text: "" });
    expect(screen.getByText("(no output)")).toBeInTheDocument();
  });

  it("does not draw a result again while the next cell is typed", () => {
    const read = vi.fn(() => "42");
    const result = {
      image: null,
      table: null,
      note: "",
      get text() {
        return read();
      },
    };
    const { rerender } = render(<CodeResult result={result} name="chart" />);
    const reads = read.mock.calls.length;
    rerender(<CodeResult result={result} name="chart" />);
    expect(screen.getByText("42")).toBeInTheDocument();
    expect(read).toHaveBeenCalledTimes(reads);
  });
});
