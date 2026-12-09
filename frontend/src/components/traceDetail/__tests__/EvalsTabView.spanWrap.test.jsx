import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { rulesOf } from "src/utils/__tests__/styleRules";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import EvalsTabView, { collectAllEvalsFromEntry } from "../EvalsTabView";
import { setWindowWidth } from "./phoneWidth.helpers";

const matchMedia = window.matchMedia;

const WIDTHS_KEY = "evals-tab-col-widths:span";
const answer = "walk4-child-llm-answer-mx057otr";
const review = "walk4-child-llm-review-mx057otr";
const prefix = "walk4-child-llm-a-deliberately-long-shared-prefix-";
const evalRow = (id, spanName) => ({
  id,
  eval_name: `Metric ${id}`,
  spanId: `span-${id}`,
  spanName,
  output_type: "pass_fail",
  result: true,
  score: 100,
});
const rows = [evalRow("answer", answer), evalRow("review", review)];
const timedChoice = {
  ...rows[0],
  created_at: "2026-11-28T08:23:09Z",
  score_items: ["very-long-choice-label"],
};
const scroller = () => screen.getByTestId("evals-table-scroller");
const inTable = () => within(scroller());

function renderEvals(evals = rows, props = {}) {
  return render(
    <EvalsTabView evals={evals} spanInView="span-root" {...props} />,
  );
}

describe("Evals Span names", () => {
  afterEach(() => {
    localStorage.removeItem(WIDTHS_KEY);
    window.matchMedia = matchMedia;
  });

  it("shows both seed span names whole with a three-line wrap", () => {
    renderEvals();

    for (const name of [answer, review]) {
      const label = inTable().getByText(name);
      expect(label).not.toHaveClass("MuiTypography-noWrap");
      expect(rulesOf(label).base).toMatchObject({
        display: "-webkit-box",
        "-webkit-box-orient": "vertical",
        "-webkit-line-clamp": "3",
        "overflow-wrap": "anywhere",
        overflow: "hidden",
      });
      expect(inTable().getByTitle(name)).toContainElement(label);
    }
  });

  it("keeps the differing part of a long name even after its peer is filtered out", () => {
    const longAnswer = `${prefix}answer-mx057otr`;
    const longReview = `${prefix}review-mx057otr`;
    renderEvals([evalRow("answer", longAnswer), evalRow("review", longReview)]);

    const assertFullName = (full, visible) => {
      const cell = within(inTable().getByTitle(full));
      expect(cell.getByText(visible)).toHaveAttribute("aria-hidden", "true");
      const fullName = cell.getByText(full);
      expect(fullName).not.toHaveAttribute("aria-hidden");
      expect(fullName).toHaveStyle({ position: "absolute", width: "1px" });
    };
    assertFullName(longAnswer, "…answer-mx057otr");
    assertFullName(longReview, "…review-mx057otr");

    fireEvent.change(screen.getByPlaceholderText("Search evals..."), {
      target: { value: "Metric answer" },
    });
    expect(inTable().queryByTitle(longReview)).not.toBeInTheDocument();
    assertFullName(longAnswer, "…answer-mx057otr");
  });

  it("keeps a name of exactly 46 Unicode code points whole", () => {
    const fullName = `${"a".repeat(45)}\u{1D11E}`;
    renderEvals([evalRow("unicode", fullName)]);

    const label = inTable().getByText(fullName);
    expect(label).not.toHaveAttribute("aria-hidden");
    expect(inTable().getByTitle(fullName)).toContainElement(label);
  });

  it("identifies the open span and gives its full name to assistive technology", () => {
    renderEvals(rows, { spanInView: "span-answer", onSelectSpan: vi.fn() });

    const label = inTable().getByText("This span");
    expect(label).toHaveAttribute("aria-hidden", "true");
    const current = within(inTable().getByTitle(answer));
    expect(current.getByText(`This span: ${answer}`)).toHaveStyle({
      position: "absolute",
      width: "1px",
    });
    expect(inTable().getByText(review)).toBeVisible();
    expect(
      inTable().getAllByRole("button", { name: "View span" }),
    ).toHaveLength(1);
  });

  it("marks the collected entry as current when the open span ID is omitted", () => {
    const collected = collectAllEvalsFromEntry({
      observation_span: { id: "root", name: "Root entry" },
      eval_scores: [{ eval_name: "Root metric" }],
      children: [
        {
          observation_span: { id: "child", name: answer },
          eval_scores: [{ eval_name: "Child metric" }],
        },
      ],
    });
    const onSelectSpan = vi.fn();
    render(<EvalsTabView evals={collected} onSelectSpan={onSelectSpan} />);

    const current = within(inTable().getByTitle("Root entry"));
    expect(current.getByText("This span")).toHaveAttribute(
      "aria-hidden",
      "true",
    );
    expect(current.getByText("This span: Root entry")).toHaveStyle({
      position: "absolute",
    });
    fireEvent.click(inTable().getByRole("button", { name: "View span" }));
    expect(onSelectSpan).toHaveBeenCalledWith("child");
  });

  it.each([
    ["35%", "70%", undefined],
    ["10%", "45%", vi.fn()],
  ])(
    "gives the untimed Span column room taken from Score (score share: %s)",
    (scoreWidth, combinedShare, onSelectSpan) => {
      renderEvals(rows, { onSelectSpan });

      const span = screen.getByTestId("evals-col-header-span");
      const score = screen.getByTestId("evals-col-header-score");
      expect(rulesOf(span).base).toMatchObject({
        width: `clamp(30%, calc(${combinedShare} - 60px), 35%)`,
        "min-width": "120px",
      });
      expect(rulesOf(score).base.width).toBe(scoreWidth);
    },
  );

  it("reserves room for Queued before transferring Score space in a mixed table", () => {
    setWindowWidth(1440);
    const pending = {
      ...rows[0],
      status: "pending",
      score: null,
      result: null,
    };
    const entry = evalRow("root", "Root entry");
    renderEvals([entry, pending], { onSelectSpan: vi.fn() });

    const score = screen.getByTestId("evals-col-header-score");
    const cells = inTable().getAllByTestId("eval-score-cell");
    const span = screen.getByTestId("evals-col-header-span");
    const pendingSpan = inTable().getByTitle(answer);
    expect(within(cells[1]).getByText("Queued")).toBeVisible();
    expect.soft(rulesOf(score).base["min-width"]).toBe("100px");
    expect.soft(rulesOf(cells[1]).base["min-width"]).toBe("100px");
    // Keep the base Span share when the original 15% Score cannot fit the
    // badge; only the room above that reserve may go to Span.
    for (const column of [span, pendingSpan]) {
      expect(rulesOf(column).base.width).toBe(
        "clamp(30%, calc(45% - 100px), 35%)",
      );
    }
  });

  it("keeps an untimed Span column at least 120px wide after restoring or resizing it", () => {
    localStorage.setItem(
      WIDTHS_KEY,
      JSON.stringify({ name: 200, score: 80, span: 100 }),
    );
    renderEvals();

    const span = screen.getByTestId("evals-col-header-span");
    expect.soft(rulesOf(span).base.width).toBe("120px");
    fireEvent.mouseDown(screen.getByTestId("evals-col-resize-span"), {
      clientX: 100,
    });
    fireEvent.mouseMove(document, { clientX: 0 });
    fireEvent.mouseUp(document);
    expect(JSON.parse(localStorage.getItem(WIDTHS_KEY)).span).toBe(120);
  });

  it("keeps the desktop timed Span at 120px with a wide Score and an old saved width", () => {
    setWindowWidth(1440);
    localStorage.setItem(
      WIDTHS_KEY,
      JSON.stringify({ name: 185, score: 140, span: 56 }),
    );
    const entry = evalRow("root", "Root entry");
    renderEvals([entry, timedChoice], { onSelectSpan: vi.fn() });

    const span = screen.getByTestId("evals-col-header-span");
    const childSpan = inTable().getByTitle(answer);
    const handle = screen.getByTestId("evals-col-resize-span");
    expect.soft(rulesOf(span).base.width).toBe("120px");
    expect.soft(rulesOf(childSpan).base.width).toBe("120px");
    fireEvent.mouseDown(handle, { clientX: 100 });
    fireEvent.mouseMove(document, { clientX: 0 });
    fireEvent.mouseUp(document);
    expect.soft(JSON.parse(localStorage.getItem(WIDTHS_KEY)).span).toBe(120);

    fireEvent.doubleClick(handle);
    expect.soft(rulesOf(span).base["min-width"]).toBe("120px");
    expect.soft(rulesOf(childSpan).base["min-width"]).toBe("120px");
    const score = screen.getByTestId("evals-col-header-score");
    expect(rulesOf(score).base.flex).toBe("0 0 140px");
  });

  it("keeps the timed table without actions compact at 1280px", () => {
    setWindowWidth(1280);
    renderEvals([timedChoice], {
      spanInView: timedChoice.spanId,
      onSelectSpan: vi.fn(),
    });

    const span = screen.getByTestId("evals-col-header-span");
    // The compact timed minimum fits the drawer's 60vw × 60% detail pane.
    expect(
      parseFloat(rulesOf(span.parentElement).base["min-width"]),
    ).toBeLessThanOrEqual(1280 * 0.6 * 0.6);
    expect(inTable().queryByRole("button", { name: "View span" })).toBeNull();
  });
});
