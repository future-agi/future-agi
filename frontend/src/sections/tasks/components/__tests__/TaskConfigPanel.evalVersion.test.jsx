import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import {
  ConfiguredEvalCard,
  formatEvalVersionLabel,
} from "../TaskConfigPanel";

describe("formatEvalVersionLabel", () => {
  it("formats pinned version strings and numbers consistently", () => {
    expect(formatEvalVersionLabel({ config: { version_pin: "v2" } })).toBe(
      "V2",
    );
    expect(
      formatEvalVersionLabel({ config: { run_config: { version_pin: "v3" } } }),
    ).toBe("V3");
    expect(formatEvalVersionLabel({ pinned_version_number: 4 })).toBe("V4");
    expect(formatEvalVersionLabel({ versionPin: "5" })).toBe("V5");
  });

  it("returns null for unpinned, latest, zero, negative, or non-integer values", () => {
    expect(formatEvalVersionLabel({})).toBeNull();
    expect(formatEvalVersionLabel({ config: { version_pin: "latest" } })).toBeNull();
    expect(formatEvalVersionLabel({ config: { version_pin: "" } })).toBeNull();
    expect(formatEvalVersionLabel({ pinned_version_number: 0 })).toBeNull();
    expect(formatEvalVersionLabel({ pinned_version_number: -1 })).toBeNull();
    expect(formatEvalVersionLabel({ pinned_version_number: 1.5 })).toBeNull();
    expect(formatEvalVersionLabel({ config: { version_pin: "0" } })).toBeNull();
    expect(formatEvalVersionLabel({ config: { version_pin: "v0" } })).toBeNull();
    expect(formatEvalVersionLabel({ config: { version_pin: "-1" } })).toBeNull();
  });
});

describe("ConfiguredEvalCard version chip", () => {
  it("renders the selected eval version chip when pinned", () => {
    render(
      <ConfiguredEvalCard
        evalItem={{
          id: "cfg-1",
          name: "Hallucination Check",
          evalType: "llm",
          model: "gpt-4o-mini",
          outputType: "pass_fail",
          config: { version_pin: "v2" },
        }}
        onEdit={vi.fn()}
        onRemove={vi.fn()}
      />,
    );

    expect(screen.getByTestId("configured-eval-version")).toHaveTextContent(
      "V2",
    );
  });

  it("omits the version chip when no version is pinned", () => {
    render(
      <ConfiguredEvalCard
        evalItem={{
          id: "cfg-2",
          name: "Latency Check",
          evalType: "code",
          config: {},
        }}
        onEdit={vi.fn()}
        onRemove={vi.fn()}
      />,
    );

    expect(
      screen.queryByTestId("configured-eval-version"),
    ).not.toBeInTheDocument();
  });
});
