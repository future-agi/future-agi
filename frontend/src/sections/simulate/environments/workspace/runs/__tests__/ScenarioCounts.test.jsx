import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";

import ScenarioCounts from "../ScenarioCounts";

describe("ScenarioCounts", () => {
  it("names one result alone and lists several after the total", () => {
    const { container, rerender } = render(
      <ScenarioCounts counts={{ failed: 1 }} />,
    );
    expect(screen.getByText("1 scenario failed")).toBeInTheDocument();
    rerender(<ScenarioCounts counts={{ flaky: 2, failed: 1, passed: 0 }} />);
    expect(container.textContent).toBe("3 scenarios: 2 flaky · 1 failed");
  });
});
