import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";

import EvalsTabView from "../EvalsTabView";

const zone = vi.hoisted(() => ({ current: "UTC" }));
vi.mock("src/utils/format-time", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    formatTraceTimestamp: (date) =>
      actual.formatTraceTimestamp(date, zone.current),
  };
});

const createdAt = "2026-05-25T11:00:08Z";
const row = (id) => ({
  id,
  eval_name: `Judge ${id}`,
  output_type: "pass_fail",
  result: true,
  score: 100,
  created_at: createdAt,
  spanId: `span-${id}`,
  spanName: "e2e.llm-call",
});
const rows = [row("a"), row("b")];
const untimedRows = rows.map((ev) => ({ ...ev, created_at: undefined }));
const header = () => screen.getByTestId("evals-col-header-name");
const cell = () => screen.getByTestId("evals-col-name-a");
const reserveFor = (timestamp) => Math.min(220, timestamp.length * 7 + 8);
const storageKey = "evals-tab-col-widths:span";

const view = (evals = rows) => (
  <EvalsTabView evals={evals} onSelectSpan={vi.fn()} />
);

describe("The Evals name column fits the run times it shows", () => {
  beforeEach(() => {
    zone.current = "UTC";
    localStorage.removeItem(storageKey);
  });

  afterEach(() => {
    localStorage.removeItem(storageKey);
  });

  it("reserves only the width needed for a UTC time and keeps the trace table compact", () => {
    render(view());

    const time = screen.getAllByTestId("eval-run-time")[0];
    expect(time).toHaveTextContent(/ UTC$/);
    const reserve = reserveFor(time.textContent);
    expect(reserve).toBeLessThan(220);
    for (const column of [header(), cell()]) {
      expect(column).toHaveStyle({ flexBasis: `${reserve}px` });
    }
    // Chevron, run time, Score, Span, Action, and padding.
    const rowMinWidth = 20 + reserve + 72 + 56 + 82 + 24;
    expect(header().parentElement).toHaveStyle({
      minWidth: `${rowMinWidth}px`,
    });
    // The 60vw drawer's 60% detail pane at 1280px, less its divider and
    // room for a vertical scrollbar, still holds the full UTC time.
    expect(rowMinWidth).toBeLessThanOrEqual(1280 * 0.6 * 0.6 - 8 - 15);
    expect(screen.getAllByRole("button", { name: "View span" })[0]).toHaveStyle(
      { whiteSpace: "nowrap" },
    );
  });

  it("allows extra room for a time with a long zone label", () => {
    zone.current = "Pacific/Chatham";
    render(view());

    expect(screen.getAllByTestId("eval-run-time")[0]).toHaveTextContent(
      / GMT\+12:45$/,
    );
    for (const column of [header(), cell()]) {
      expect(column).toHaveStyle({ flexBasis: "220px" });
    }
  });

  it("keeps the existing default layout when no row has a run time", () => {
    render(view(untimedRows));

    expect(screen.queryByTestId("eval-run-time")).toBeNull();
    expect(header()).toHaveStyle({ width: "30%" });
  });

  it("raises a saved width when timed rows arrive and cannot be dragged below their reserve", () => {
    localStorage.setItem(
      storageKey,
      JSON.stringify({ name: 165, score: 72, span: 92 }),
    );
    const { rerender } = render(view(untimedRows));
    expect(header()).toHaveStyle({ width: "165px" });

    rerender(view());
    const reserve = reserveFor(
      screen.getAllByTestId("eval-run-time")[0].textContent,
    );
    expect(header()).toHaveStyle({ width: `${reserve}px` });
    expect(cell()).toHaveStyle({ width: `${reserve}px` });

    fireEvent.mouseDown(screen.getByTestId("evals-col-resize-name"), {
      clientX: 100,
    });
    fireEvent.mouseMove(document, { clientX: 0 });
    fireEvent.mouseUp(document);

    expect(header()).toHaveStyle({ width: `${reserve}px` });
    expect(JSON.parse(localStorage.getItem(storageKey))).toMatchObject({
      name: reserve,
    });
  });
});
