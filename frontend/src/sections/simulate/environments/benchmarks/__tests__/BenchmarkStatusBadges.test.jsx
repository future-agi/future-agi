import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import {
  BenchmarkJobStatusBadge,
  ParityResult,
  TestOnlyBadge,
} from "../BenchmarkStatusBadges";

describe("BenchmarkJobStatusBadge", () => {
  it.each([
    ["queued", "Queued"],
    ["provisioning", "Provisioning"],
    ["cleaning_up", "Cleaning up"],
    ["retry_wait", "Retrying"],
    ["failed", "Failed"],
  ])("labels the %s stage as %s", (status, label) => {
    render(<BenchmarkJobStatusBadge status={status} />);
    expect(screen.getByTestId("benchmark-job-status")).toHaveTextContent(label);
  });

  it("renders nothing for an unknown or missing stage", () => {
    const { container } = render(<BenchmarkJobStatusBadge status={null} />);
    expect(container).toBeEmptyDOMElement();
  });
});

describe("ParityResult", () => {
  it("shows the verdict and the counts as separate text", () => {
    render(
      <ParityResult isMatched detail="11 of 11, including 1 known failure" />,
    );
    expect(screen.getByText("Matched")).toBeInTheDocument();
    expect(
      screen.getByText("11 of 11, including 1 known failure"),
    ).toBeInTheDocument();
  });

  it("says Not matched when parity failed", () => {
    render(<ParityResult isMatched={false} />);
    expect(screen.getByText("Not matched")).toBeInTheDocument();
  });
});

describe("TestOnlyBadge", () => {
  it("renders the Test-only label once", () => {
    render(<TestOnlyBadge />);
    expect(screen.getAllByText("Test-only")).toHaveLength(1);
  });
});
