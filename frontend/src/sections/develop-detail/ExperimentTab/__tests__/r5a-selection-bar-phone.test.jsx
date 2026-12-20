// Walk row 24: at 390 px the action strip cut off "Side by side" and hid
// later actions. At 640 px the available width still isn't enough for one
// line. The strip must wrap whenever its container runs out of room.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "src/utils/test-utils";
import axios from "src/utils/axios";
import SelectionBar from "../SelectionBar";

const PHONE = "max-width:639.95px";

const run = (n) => ({
  run_id: `r${n}`,
  label: `#${n}`,
  experiment_id: `e${n}`,
  experiment_name: `Experiment ${n}`,
  status: "Completed",
  listed: true,
  dataset_version: { id: "snapshot", number: 1 },
  trials: 1,
  progress: { done: 10, total: 10 },
  success_rate: { passed: 8, total: 10 },
});
const RUNS = [run(3), run(2), run(1)];

const norm = (s) => String(s ?? "").replace(/\s+/g, "");

// Every emitted CSS rule for one class: `{ media, style }`, media "" when
// the rule is not inside a media query.
function rulesFor(el) {
  const classes = [...el.classList].map((c) => `.${c}`);
  const out = [];
  const walk = (rules, media) => {
    for (const rule of [...rules]) {
      if (rule.cssRules && rule.media) {
        walk(rule.cssRules, norm(rule.media.mediaText));
      } else if (rule.selectorText && classes.includes(rule.selectorText)) {
        out.push({ media, style: rule.style });
      }
    }
  };
  for (const sheet of [...document.styleSheets]) walk(sheet.cssRules, "");
  return out;
}
const prop = (rules, media, name) =>
  rules
    .filter((r) => r.media === media)
    .map((r) => r.style.getPropertyValue(name))
    .filter(Boolean)
    .pop() ?? "";

let client;
beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  vi.spyOn(axios, "get").mockImplementation(() =>
    Promise.resolve({ data: { result: {} } }),
  );
});
afterEach(() => {
  cleanup();
  client.clear();
  vi.restoreAllMocks();
});

const bar = () =>
  render(
    <QueryClientProvider client={client}>
      <SelectionBar
        selected={RUNS}
        allRuns={RUNS}
        datasetId="dataset"
        canEdit
        canDelete
        navigate={vi.fn()}
        onPin={vi.fn()}
        onRerun={vi.fn()}
        onDelete={vi.fn()}
        onCancel={vi.fn()}
        onFilterToSelected={vi.fn()}
      />
    </QueryClientProvider>,
  );
// The row that holds the count and every action.
const strip = () => screen.getByText("3 runs selected").parentElement;

describe("Experiments selection bar", () => {
  it("lets actions wrap based on available width, not a phone breakpoint", () => {
    bar();
    const rules = rulesFor(strip());
    expect(prop(rules, "", "flex-wrap")).toBe("wrap");
    expect(
      rules.some((r) => r.style.getPropertyValue("flex-wrap") === "nowrap"),
    ).toBe(false);
  });

  it("has no sideways scroller that cuts a label at the bar's edge", () => {
    bar();
    const rules = rulesFor(strip());
    expect(prop(rules, `(${PHONE})`, "overflow-x")).not.toMatch(/auto|scroll/);
    expect(prop(rules, "", "overflow-x")).not.toMatch(/auto|scroll/);
  });

  it("keeps the count first and Compare the first action, without breaking labels", () => {
    bar();
    const order = [...strip().children].map(
      (c) =>
        c.getAttribute("data-testid") ??
        (c.tagName === "HR" ? "divider" : c.textContent.trim()),
    );
    expect(order).toEqual([
      "3 runs selected",
      expect.stringMatching(/^Compare 3 runs/),
      "Side by side (3)",
      "Pairwise review",
      "Pin as baseline",
      "Rerun",
      "run-selection-more",
      "Delete",
      "divider",
      expect.stringMatching(/^Clear/),
    ]);
    // Every label stays on one line.
    for (const name of [
      /Compare 3 runs/,
      /Side by side/,
      /Pairwise review/,
      /Pin as baseline/,
      /Rerun/,
      /Delete/,
      /Clear/,
    ])
      expect(
        prop(rulesFor(screen.getByRole("button", { name })), "", "white-space"),
      ).toBe("nowrap");
    expect(
      screen.getByRole("toolbar", { name: "3 runs selected" }),
    ).toHaveAttribute("data-testid", "selection-bar");
  });
});
