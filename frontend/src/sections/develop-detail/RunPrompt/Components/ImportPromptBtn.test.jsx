import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";
import ImportPromptBtn from "./ImportPromptBtn";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));

// On a 390 px phone the Run prompt drawer squeezed "Import prompt" beside
// the Prompt template heading until the label spilled past the button
// (scrollWidth 95 > 91). The button now keeps the width of its label and
// the heading beside it wraps instead.

describe("Import prompt button", () => {
  it.each([
    [false, "Import prompt"],
    [true, "Remove Prompt"],
  ])(
    "keeps its whole label inside the button (imported %s)",
    (imported, label) => {
      render(<ImportPromptBtn promptImportred={imported} onClick={vi.fn()} />);
      const button = screen.getByRole("button", { name: label });
      const base = rulesOf(button).base ?? {};
      // A flex row may not squeeze it below the width of its label...
      expect(base["flex-shrink"]).toBe("0");
      // ...and the label stays on one line inside it.
      expect(base["white-space"]).toBe("nowrap");
    },
  );
});
