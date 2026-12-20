import { describe, expect, it } from "vitest";
import { createTheme } from "@mui/material/styles";
import { dsPalette } from "src/theme/ds-tokens";
import {
  stepDiffColor,
  stepErrorColor,
  stepKindColor,
} from "../stepKindColor";
import { checkSentences } from "../storyModel";

describe("task-compare DS tokens and structured status rows", () => {
  it.each(["light", "dark"])(
    "resolves step-kind and status colors from DS palette in %s mode",
    (mode) => {
      const palette = dsPalette(mode);
      const theme = createTheme({ palette });

      expect(stepKindColor(theme, "retrieval")).toBe(palette.data[0]);
      expect(stepKindColor(theme, "reply")).toBe(palette.data[1]);
      expect(stepKindColor(theme, "tool")).toBe(palette.data[2]);
      expect(stepKindColor(theme, "file_edit")).toBe(palette.data[3]);
      expect(stepKindColor(theme, "command")).toBe(palette.data[3]);
      expect(stepKindColor(theme, "test")).toBe(palette.data[3]);
      expect(stepKindColor(theme, "subagent")).toBe(palette.data[3]);
      expect(stepKindColor(theme, "customer")).toBe(palette.data[7]);
      expect(stepKindColor(theme, "end")).toBe(palette.status.neutral.solid);
      const neutralFallback = palette.border?.strong ?? palette.divider;
      expect(stepKindColor(theme, "think")).toBe(neutralFallback);
      expect(stepKindColor(theme, "unknown_future_kind")).toBe(neutralFallback);
      expect(stepErrorColor(theme)).toBe(palette.status.danger.fg);
      expect(stepDiffColor(theme)).toBe(palette.status.discovery.fg);
    },
  );

  it("emits Solar icon names and plain labels without typed status glyphs", () => {
    const rows = checkSentences(
      [
        { key: "refund_once", passed: true },
        {
          key: "order_found",
          passed: false,
          evidence: "404 for 8830",
          cause_step_n: 2,
        },
        { key: "refund_amount", passed: null },
      ],
      [
        { key: "refund_once", name: "Refund issued once" },
        { key: "order_found", name: "Order found" },
        { key: "refund_amount", name: "Refund amount" },
      ],
    );

    expect(rows[0]).toMatchObject({
      tone: "pass",
      icon: "solar:check-circle-bold",
      text: "Refund issued once",
    });
    expect(rows[1]).toMatchObject({
      tone: "fail",
      icon: "solar:close-circle-bold",
      text: "Order found — 404 for 8830",
      stepN: 2,
    });
    expect(rows[2]).toMatchObject({
      tone: "none",
      icon: "solar:minus-circle-linear",
      text: "Refund amount: not checked",
    });
    for (const row of rows) {
      expect(row.text).not.toMatch(/^[✓✕✗–]\s/);
    }
  });
});
