import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import CodeInterpreterPanel from "../detail/CodeInterpreterPanel";
import CodeResult from "../detail/CodeResult";
import { CAPS, renderSandboxes, sandboxView } from "./helpers";

const PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk";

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
      { jpeg: "AAAA" },
    );
    const [first, second] = screen.getAllByTestId("code-cell-image");
    expect(first).toHaveAttribute("src", `data:image/png;base64,${PNG}`);
    expect(first).toHaveAttribute("alt", "<Figure size 640x480 with 1 Axes>");
    expect(second).toHaveAttribute("src", "data:image/jpeg;base64,AAAA");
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

  it("shows a very large picture as text with a download", async () => {
    await runCell({
      text: "<Map of 100,000 places>",
      svg: `<svg xmlns="http://www.w3.org/2000/svg">${"<rect/>".repeat(100_000)}</svg>`,
    });
    expect(screen.queryByTestId("code-cell-image")).toBeNull();
    expect(screen.getByTestId("code-cell-result")).toHaveTextContent(
      "<Map of 100,000 places>",
    );
    expect(screen.getByText(/picture is very large/)).toBeInTheDocument();
    expect(screen.getByTestId("code-cell-download")).toHaveAttribute(
      "download",
      "chart-4-1.svg",
    );
  }, 60_000);

  it("doesn't call a small picture large when it can't be drawn", async () => {
    await runCell({
      text: "<Logo>",
      svg: '<svg xmlns="http://www.w3.org/2000/svg"><filter id="soft"/><path filter="url(#soft)"/></svg>',
    });
    expect(screen.queryByTestId("code-cell-image")).toBeNull();
    expect(screen.getByText(/picture can't be drawn here/)).toBeInTheDocument();
    expect(screen.queryByText(/large/)).toBeNull();
    expect(screen.getByTestId("code-cell-download")).toBeInTheDocument();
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
      { text: "<Drawing>", svg: '<svg xmlns="http://www.w3.org/2000/svg">' },
      { svg: '<svg xmlns="http://www.w3.org/2000/svg">\uD800</svg>' },
    );
    expect(screen.queryByTestId("code-cell-image")).toBeNull();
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

  it("says that there is no output when a result has nothing to show", async () => {
    await runCell(null, "", { text: "" }, { isMainResult: true });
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
