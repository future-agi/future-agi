import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";

vi.mock("src/components/svg-color/svg-color", () => ({
  default: () => null,
}));

import AlertTabs from "../components/AlertTabs";

// The Create Alerts drawer's two step tabs share one row. On a 390px phone
// each tab is about 170px wide, and "Set Alert Configuration" kept to one
// line, so it ran past the right edge of its box. Below sm the label wraps
// inside the tab; from sm up it stays on one line.

const PHONE = "@media(max-width:599.95px)";

const renderTabs = () =>
  render(
    <AlertTabs
      tabs={[
        { title: "Select Alert Type" },
        { title: "Set Alert Configuration" },
      ]}
      currentTab={1}
      completedIndexes={[0]}
      onChange={vi.fn()}
    />,
  );

const tab = (name) => screen.getByRole("button", { name: new RegExp(name) });

describe("Create alert step tabs on a phone", () => {
  it("wraps the step label inside its tab below sm and keeps one line from sm up", () => {
    renderTabs();
    for (const name of ["Select Alert Type", "Set Alert Configuration"]) {
      const phone = rulesOf(tab(name))[PHONE] ?? {};
      expect(phone["white-space"]).toBe("normal");
      expect(phone["min-width"]).toBe("0");
      expect(phone.height).toBe("auto");
      // The button keeps its own centring, so the step number stays in the
      // middle of its square; only the label lines start at the left.
      expect(phone["text-align"]).toBeUndefined();

      // The label itself may shrink below its one-line width, and its
      // wrapped lines start at the left.
      const label = screen.getByText(name);
      expect(rulesOf(label)[PHONE]?.["text-align"]).toBe("left");
      expect(rulesOf(label.parentElement)[PHONE]?.["min-width"]).toBe("0");

      // Nothing changes from sm up: the label keeps the button's one line
      // and the tab fills its half of the row.
      const rules = rulesOf(tab(name));
      expect(Object.keys(rules).filter((m) => m.includes("min-width"))).toEqual(
        [],
      );
      expect(rules.base["white-space"]).not.toBe("normal");
      expect(rules.base.height).toBeUndefined();
      expect(rules.base.width).toBe("100%");
    }
  });

  it("keeps the step number box its own size, with the number centred, when the label wraps", () => {
    renderTabs();
    const label = screen.getByText("Set Alert Configuration");
    const numberBox = label.previousElementSibling;
    expect(numberBox).toHaveTextContent("2");
    const phone = rulesOf(numberBox)[PHONE] ?? {};
    expect(phone["flex-shrink"]).toBe("0");
    expect(phone["text-align"]).toBe("center");
  });
});
