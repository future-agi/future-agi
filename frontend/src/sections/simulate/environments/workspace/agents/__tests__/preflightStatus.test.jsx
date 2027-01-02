import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { PreflightReport } from "../PreflightStatus";

vi.mock("src/api/simulate-environments/sandboxLogs", () => ({
  useAgentVersionPreflightLogs: () => ({ data: null }),
}));

describe("PreflightReport", () => {
  it("stays quiet for an empty report when no fallback is given", () => {
    const { container } = render(<PreflightReport report={{ checks: [] }} />);
    expect(container).toBeEmptyDOMElement();

    const { container: none } = render(<PreflightReport report={null} />);
    expect(none).toBeEmptyDOMElement();
  });

  it("renders the fallback when the report is empty or missing", () => {
    render(<PreflightReport report={null} fallback="No check detail available." />);
    expect(screen.getByTestId("preflight-report")).toHaveTextContent(
      "No check detail available.",
    );
  });

  it("renders report lines instead of the fallback when checks exist", () => {
    render(
      <PreflightReport
        report={{
          checks: [{ id: "creds", label: "Credentials", status: "failed" }],
        }}
        fallback="No check detail available."
      />,
    );
    expect(screen.getByTestId("preflight-report")).toHaveTextContent(
      "Credentials: failed",
    );
    expect(
      screen.queryByText("No check detail available."),
    ).not.toBeInTheDocument();
  });
});
