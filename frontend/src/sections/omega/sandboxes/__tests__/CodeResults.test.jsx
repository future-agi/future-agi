import React from "react";
import { fireEvent, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import CodeInterpreterPanel from "../detail/CodeInterpreterPanel";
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

  it("says when a picture was too large to send", async () => {
    await runCell({ text: "<Figure>", omitted: ["png"] });
    expect(
      screen.getByText(/picture is too large to show here/),
    ).toBeInTheDocument();
  });
});
