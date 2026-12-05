import React from "react";
import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";

import { render } from "src/utils/test-utils";

vi.mock("apexcharts", () => ({ default: vi.fn() }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));

import { StatusCell } from "../components/AlertsListView/AlertCells";

describe("alerts list StatusCell", () => {
  it("labels a monitor without a project as needing one", () => {
    render(<StatusCell value="needs_project" />);

    expect(screen.getByText("Needs a project")).toBeInTheDocument();
    expect(screen.queryByText("Needs_project")).not.toBeInTheDocument();
  });

  it.each([
    ["healthy", "Healthy"],
    ["triggered", "Triggered"],
  ])("keeps the %s label", (value, label) => {
    render(<StatusCell value={value} />);

    expect(screen.getByText(label)).toBeInTheDocument();
  });
});
