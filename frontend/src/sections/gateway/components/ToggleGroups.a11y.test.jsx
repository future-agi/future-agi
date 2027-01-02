import React, { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import ComponentRangeToggle from "./RangeToggle";
import AnalyticsRangeToggle from "../analytics/RangeToggle";
import GroupByToggle from "../analytics/GroupByToggle";
import CodeSnippet from "../models/CodeSnippet";

vi.mock("src/components/svg-color", () => ({ default: () => null }));

const RANGES = [
  { value: "24h", label: "24h" },
  { value: "7d", label: "7d" },
  { value: "30d", label: "30d" },
];

describe("Gateway ToggleButtonGroup controls keyboard navigation", () => {
  it("navigates components/RangeToggle with arrow keys and Home/End", () => {
    function Harness() {
      const [val, setVal] = useState("7d");
      return (
        <ComponentRangeToggle value={val} options={RANGES} onChange={setVal} />
      );
    }
    render(<Harness />);
    const b24 = screen.getByRole("button", { name: "24h" });
    const b7 = screen.getByRole("button", { name: "7d" });
    const b30 = screen.getByRole("button", { name: "30d" });

    expect(b7).toHaveAttribute("tabindex", "0");
    expect(b24).toHaveAttribute("tabindex", "-1");

    b7.focus();
    fireEvent.keyDown(b7, { key: "ArrowRight" });
    expect(b30).toHaveAttribute("aria-pressed", "true");
    expect(document.activeElement).toBe(b30);

    fireEvent.keyDown(b30, { key: "Home" });
    expect(b24).toHaveAttribute("aria-pressed", "true");
    expect(document.activeElement).toBe(b24);
  });

  it("navigates analytics/RangeToggle and GroupByToggle with arrow keys", () => {
    function Harness() {
      const [range, setRange] = useState("24h");
      const [group, setGroup] = useState("model");
      return (
        <>
          <AnalyticsRangeToggle
            value={range}
            options={RANGES}
            onChange={setRange}
          />
          <GroupByToggle
            value={group}
            options={[
              { value: "model", label: "Model" },
              { value: "provider", label: "Provider" },
            ]}
            onChange={setGroup}
          />
        </>
      );
    }
    render(<Harness />);
    const r24 = screen.getByRole("button", { name: "24h" });
    const r30 = screen.getByRole("button", { name: "30d" });
    r24.focus();
    fireEvent.keyDown(r24, { key: "End" });
    expect(r30).toHaveAttribute("aria-pressed", "true");
    expect(document.activeElement).toBe(r30);

    const model = screen.getByRole("button", { name: "Model" });
    const provider = screen.getByRole("button", { name: "Provider" });
    model.focus();
    fireEvent.keyDown(model, { key: "ArrowLeft" });
    expect(provider).toHaveAttribute("aria-pressed", "true");
    expect(document.activeElement).toBe(provider);
  });

  it("navigates CodeSnippet language toggles with arrow keys", () => {
    render(
      <CodeSnippet
        snippets={[
          { key: "curl", label: "cURL", code: "curl https://x" },
          { key: "python", label: "Python", code: "import openai" },
        ]}
      />,
    );
    const curl = screen.getByRole("button", { name: "cURL" });
    const python = screen.getByRole("button", { name: "Python" });
    curl.focus();
    fireEvent.keyDown(curl, { key: "ArrowRight" });
    expect(python).toHaveAttribute("aria-pressed", "true");
    expect(document.activeElement).toBe(python);
  });
});
