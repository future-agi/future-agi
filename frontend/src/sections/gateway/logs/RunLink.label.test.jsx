import React from "react";
import { MemoryRouter } from "react-router-dom";
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import RunLink from "./RunLink";

const hidden = vi.hoisted(() => ({ runs: false }));
vi.mock("../shell/page-status", async (importOriginal) => ({
  ...(await importOriginal()),
  isGatewayPageHidden: (pageId) => pageId === "runs" && hidden.runs,
}));

// Raw ids (A6): a labelled run link reads its label, not the run id.
describe("RunLink with a label", () => {
  it("links to the run without printing or titling the id", () => {
    hidden.runs = false;
    render(
      <MemoryRouter>
        <RunLink runId="run_abc123" label="Open run" />
      </MemoryRouter>,
    );
    const link = screen.getByRole("link", { name: "Open run" });
    expect(link).toHaveAttribute("href", "/dashboard/gateway/runs/run_abc123");
    expect(link).not.toHaveAttribute("title");
    expect(screen.queryByText("run_abc123")).toBeNull();
  });

  it("renders nothing while the runs pages are hidden", () => {
    hidden.runs = true;
    const { container } = render(
      <MemoryRouter>
        <RunLink runId="run_abc123" label="Open run" />
      </MemoryRouter>,
    );
    expect(container).toBeEmptyDOMElement();
  });
});
