import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import DivergenceRibbon from "../DivergenceRibbon";
import CardsView from "../CardsView";
import { stepKindColor } from "../stepKindColor";

const makeTheme = (mode) => createTheme({ palette: palette(mode) });

const STEPS = [
  { n: 1, kind: "customer", name: "User prompt", ms: 10 },
  { n: 2, kind: "retrieval", name: "Search docs", ms: 40 },
  { n: 3, kind: "tool", name: "lookup", ms: 50 },
  { n: 4, kind: "file_edit", name: "edit.py", ms: 30 },
  { n: 5, kind: "command", name: "pytest", ms: 80 },
  { n: 6, kind: "reply", name: "Answer", ms: 20 },
  { n: 7, kind: "think", name: "Reason", ms: 15 },
  { n: 8, kind: "end", name: "Done", ms: 5 },
  { n: 9, kind: "unknown_custom", name: "Fallback", ms: 5 },
];

describe("task-compare stepKindColor parity across DivergenceRibbon and CardsView (C0931)", () => {
  for (const mode of ["light", "dark"]) {
    it(`uses the exact same DS theme color for every non-error step kind in ${mode} mode`, () => {
      const theme = makeTheme(mode);
      const lane = {
        id: "run-1",
        label: "Run 1",
        name: "Baseline",
        color: { solid: theme.palette.data[0] },
        checks: [],
        steps: STEPS,
        trial: {
          steps: STEPS,
          final_answer: "ok",
        },
        verdict: { key: "pass", label: "Pass" },
      };
      const rows = STEPS.map((step) => ({
        id: `row-${step.n}`,
        cells: [{ type: "step", step }],
      }));

      const ribbon = render(
        <ThemeProvider theme={theme}>
          <DivergenceRibbon
            rows={rows}
            lanes={[lane]}
            onSelect={vi.fn()}
          />
        </ThemeProvider>,
      );

      const cards = render(
        <ThemeProvider theme={theme}>
          <CardsView
            lanes={[lane]}
            defaultIds={["run-1"]}
            onPromote={vi.fn()}
          />
        </ThemeProvider>,
      );

      for (const step of STEPS) {
        const ribbonBlock = ribbon.container.querySelector(
          `[data-step-kind="${step.kind}"]`,
        );
        const cardBlock = cards.container.querySelector(
          `[data-step-kind="${step.kind}"]`,
        );
        expect(ribbonBlock).not.toBeNull();
        expect(cardBlock).not.toBeNull();

        const ribbonBg = window.getComputedStyle(ribbonBlock).backgroundColor;
        const cardBg = window.getComputedStyle(cardBlock).backgroundColor;
        expect(ribbonBg).toBeTruthy();
        expect(cardBg).toBe(ribbonBg);
      }

      // Unknown kind uses the defined fallback (same as `think`).
      expect(stepKindColor(theme, "unknown_custom")).toBe(
        stepKindColor(theme, "think"),
      );
      // Code-change kinds (file_edit, command, test) share one category color,
      // distinct from `think`.
      expect(stepKindColor(theme, "file_edit")).toBe(
        stepKindColor(theme, "command"),
      );
      expect(stepKindColor(theme, "file_edit")).not.toBe(
        stepKindColor(theme, "think"),
      );
    });
  }
});
