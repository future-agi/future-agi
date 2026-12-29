import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import CustomCompareColumnHeader from "../CustomCompareColumnHeader";

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-testid="header-icon" data-icon={icon} />,
}));
vi.mock("src/components/svg-color", () => ({
  default: ({ src }) => <span data-testid="header-icon" data-src={src} />,
}));

// The compare API's column_config is snake_case (origin_type, data_type);
// getEachCompareColumnDef passes that raw object through as `col`.
const renderHeader = (col) =>
  render(<CustomCompareColumnHeader displayName="output" col={col} hideMenu />);

describe("CustomCompareColumnHeader reads the compare API's field names", () => {
  it("shows the evaluation icon for origin_type evaluation", () => {
    renderHeader({ origin_type: "evaluation", data_type: "text" });
    expect(screen.getByTestId("header-icon")).toHaveAttribute(
      "data-icon",
      "solar:check-circle-linear",
    );
  });

  it("shows the run-prompt icon for origin_type run_prompt", () => {
    renderHeader({ origin_type: "run_prompt", data_type: "text" });
    expect(screen.getByTestId("header-icon")).toHaveAttribute(
      "data-src",
      "/assets/icons/action_buttons/ic_run_prompt.svg",
    );
  });

  it("falls back to the data_type icon for plain dataset columns", () => {
    renderHeader({ origin_type: "OTHERS", data_type: "json" });
    expect(screen.getByTestId("header-icon")).toHaveAttribute(
      "data-icon",
      "solar:braces-linear",
    );
  });

  it("does not read camelCase keys the API never sends", () => {
    renderHeader({ originType: "evaluation", dataType: "json" });
    expect(screen.queryByTestId("header-icon")).not.toBeInTheDocument();
    expect(screen.getByText("output")).toBeInTheDocument();
  });
});
