import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import DivergenceRibbon, { RibbonKey } from "../DivergenceRibbon";
import CardsView from "../CardsView";
import { KIND_WORD } from "../StepCell";
import { stepKindColor } from "../stepKindColor";

const makeTheme = (mode) => createTheme({ palette: palette(mode) });

const UNKNOWN_KIND = "not_a_known_kind";

// The token every step kind must use. Categories read the DS data palette;
// `end` reads the neutral status token; `think` and unknown kinds share the
// neutral fallback. Every kind in the step model must be listed here.
const fallbackToken = (theme) =>
  theme.palette.border?.strong ?? theme.palette.divider;
const kindTokens = (theme) => {
  const { data, status, text } = theme.palette;
  return {
    retrieval: data[0],
    reply: data[1],
    tool: data[2],
    file_edit: data[3],
    command: data[3],
    test: data[3],
    subagent: data[3],
    customer: data[7],
    think: fallbackToken(theme),
    end: status?.neutral?.solid ?? text.secondary,
  };
};
const expectedToken = (theme, kind) => {
  const tokens = kindTokens(theme);
  return kind in tokens ? tokens[kind] : fallbackToken(theme);
};

// Legend label -> the kinds that swatch stands for.
const LEGEND_KINDS = {
  Customer: ["customer"],
  Reply: ["reply"],
  "Tool call": ["tool"],
  Search: ["retrieval"],
  "Code change": ["file_edit", "command", "test"],
  Thinking: ["think"],
  End: ["end"],
};

const KINDS = [...Object.keys(KIND_WORD), UNKNOWN_KIND];
const STEPS = KINDS.map((kind, i) => ({
  n: i + 1,
  kind,
  name: `Step ${i + 1}`,
  ms: 10,
}));

// Normalise any CSS colour the way the browser reports computed colours.
const cssColor = (value) => {
  const el = document.createElement("div");
  el.style.backgroundColor = value;
  return el.style.backgroundColor;
};
const bg = (el) => window.getComputedStyle(el).backgroundColor;

function renderViews(theme) {
  const lane = {
    id: "run-1",
    label: "Run 1",
    name: "Baseline",
    color: { solid: theme.palette.data[0] },
    checks: [],
    steps: STEPS,
    trial: { steps: STEPS, final_answer: "ok" },
    verdict: { key: "pass", label: "Pass" },
  };
  const rows = STEPS.map((step) => ({
    id: `row-${step.n}`,
    cells: [{ type: "step", step }],
  }));
  const ribbon = render(
    <ThemeProvider theme={theme}>
      <DivergenceRibbon rows={rows} lanes={[lane]} onSelect={vi.fn()} />
    </ThemeProvider>,
  );
  const cards = render(
    <ThemeProvider theme={theme}>
      <CardsView
        lanes={[lane]}
        defaultIds={["run-1"]}
        onPromote={vi.fn()}
        onOpenSteps={vi.fn()}
      />
    </ThemeProvider>,
  );
  const legend = render(
    <ThemeProvider theme={theme}>
      <RibbonKey />
    </ThemeProvider>,
  );
  return { ribbon, cards, legend };
}

describe("task-compare step-kind colours match across ribbon, cards and legend", () => {
  it("lists a token for every step kind in the step model", () => {
    const tokens = kindTokens(makeTheme("light"));
    for (const kind of Object.keys(KIND_WORD)) {
      expect(tokens, kind).toHaveProperty(kind);
    }
  });

  it.each(["light", "dark"])(
    "uses the same token for every step kind in %s mode",
    (mode) => {
      const theme = makeTheme(mode);
      const { ribbon, cards, legend } = renderViews(theme);

      for (const kind of KINDS) {
        const want = expectedToken(theme, kind);
        expect(cssColor(want), kind).not.toBe("");
        expect(stepKindColor(theme, kind), kind).toBe(want);

        const ribbonBlock = ribbon.container.querySelector(
          `[data-step-kind="${kind}"]`,
        );
        const cardBlock = cards.container.querySelector(
          `[data-step-kind="${kind}"]`,
        );
        expect(ribbonBlock, `ribbon ${kind}`).not.toBeNull();
        expect(cardBlock, `cards ${kind}`).not.toBeNull();
        expect(bg(ribbonBlock), `ribbon ${kind}`).toBe(cssColor(want));
        expect(bg(cardBlock), `cards ${kind}`).toBe(cssColor(want));
      }

      for (const [label, kinds] of Object.entries(LEGEND_KINDS)) {
        const item = within(legend.container).getByText(label);
        const swatch = item.querySelector("i");
        expect(swatch, `legend ${label}`).not.toBeNull();
        for (const kind of kinds) {
          expect(bg(swatch), `legend ${label} / ${kind}`).toBe(
            cssColor(expectedToken(theme, kind)),
          );
        }
      }
    },
  );

  it.each(["light", "dark"])(
    "gives unknown kinds the defined fallback in %s mode",
    (mode) => {
      const theme = makeTheme(mode);
      const fallback = fallbackToken(theme);
      expect(stepKindColor(theme, UNKNOWN_KIND)).toBe(fallback);
      expect(stepKindColor(theme, undefined)).toBe(fallback);
      expect(stepKindColor(theme, UNKNOWN_KIND)).toBe(
        stepKindColor(theme, "think"),
      );
    },
  );
});
