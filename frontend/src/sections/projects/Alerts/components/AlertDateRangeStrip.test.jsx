import React from "react";
import { describe, expect, it } from "vitest";
import { Button, ButtonGroup } from "@mui/material";
import { render, screen } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";
import AlertDateRangeStrip from "./AlertDateRangeStrip";

// In the Create Alerts drawer ("Set Alert Configuration") the strip was one
// row 409 px wide on a 390 px phone: 6M was cut and 12M sat off screen
// under a parent that hides overflow, so it could not be reached. Below sm
// the strip now wraps its ranges inside the screen width, the same way the
// alert details page does, so every range can be tapped and tabbed to.

const PHONE = "@media(max-width:599.95px)";
const RANGES = ["Custom", "Today", "Yesterday", "7D", "30D", "3M", "6M", "12M"];

const renderStrip = (props = {}) => {
  render(
    <AlertDateRangeStrip {...props}>
      <ButtonGroup data-testid="ranges">
        {RANGES.map((r) => (
          <Button key={r}>{r}</Button>
        ))}
      </ButtonGroup>
    </AlertDateRangeStrip>,
  );
  const sizer = screen.getByTestId("ranges").parentElement;
  return { sizer, scroller: sizer.parentElement };
};

// The rules emotion wrote for the strip's class, split into those inside a
// phone media block and those outside any (balanced braces, so a match can
// never run past the end of the media block).
const stripRules = (sizer) => {
  const css = [...document.querySelectorAll("style")]
    .map((s) => s.textContent)
    .join("\n");
  const cls = [...sizer.classList].find((c) => c.startsWith("css-"));
  const phone = [];
  const other = [];
  let i = 0;
  while (i < css.length) {
    const open = css.indexOf("{", i);
    if (open === -1) break;
    const head = css.slice(i, open).trim();
    if (head.startsWith("@media")) {
      let depth = 1;
      let j = open + 1;
      while (depth && j < css.length) {
        if (css[j] === "{") depth += 1;
        if (css[j] === "}") depth -= 1;
        j += 1;
      }
      const body = css.slice(open + 1, j - 1);
      (/max-width:\s*599\.95px/.test(head) ? phone : other).push(body);
      i = j;
    } else {
      const close = css.indexOf("}", open);
      other.push(`${head}{${css.slice(open + 1, close)}}`);
      i = close + 1;
    }
  }
  const mine = (blocks) =>
    blocks
      .join("")
      .split("}")
      .map((r) => r.trim())
      // Emotion also writes an empty rule for the class itself.
      .filter((r) => r.includes(`.${cls}`) && !r.endsWith("{"));
  return { phone: mine(phone), other: mine(other) };
};

describe("Alert date range strip on a phone", () => {
  it("wraps the ranges inside the screen width by default, as in the Create Alerts drawer", () => {
    const { sizer } = renderStrip();
    const phone = rulesOf(sizer)[PHONE] ?? {};
    // The strip may not grow past the screen, so a wrapped row fits.
    expect(phone["max-width"]).toBe("100%");
    const { phone: rules } = stripRules(sizer);
    // The range group wraps onto more lines below sm.
    expect(
      rules.some(
        (r) =>
          r.includes(" .MuiButtonGroup-root{") && r.includes("flex-wrap:wrap"),
      ),
    ).toBe(true);
  });

  it("wraps the same way on the alert details page", () => {
    const { sizer } = renderStrip({ wrapOnPhone: true });
    expect(rulesOf(sizer)[PHONE]?.["max-width"]).toBe("100%");
  });

  it("adds no styles from sm up", () => {
    const { sizer, scroller } = renderStrip();
    for (const el of [sizer, scroller]) {
      const media = Object.keys(rulesOf(el)).filter(
        (m) => m !== PHONE && m !== "base",
      );
      expect(media).toEqual([]);
      expect(rulesOf(el).base ?? {}).toEqual({});
      // Nor any nested rule outside the phone media query.
      expect(stripRules(el).other).toEqual([]);
    }
  });
});
