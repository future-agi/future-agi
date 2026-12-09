import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import { formatTraceTimestamp } from "src/utils/format-time";

import EvalsTabView, { collectAllEvalsFromEntry } from "../EvalsTabView";

const times = ["2026-11-24T04:38:00Z", "2026-11-24T04:38:14Z"];
const runs = collectAllEvalsFromEntry({
  observation_span: { id: "span-1", name: "agent" },
  eval_scores: times.map((created_at) => ({
    eval_name: "Judge",
    eval_config_id: "cfg",
    output_type: "pass_fail",
    result: true,
    score: 100,
    created_at,
  })),
});

const nameCell = (ev) => screen.getByTestId(`evals-col-name-${ev.id}`);

describe("Evals tab run times", () => {
  it("shows both runs with distinct seconds, a year and a zone like Start time", () => {
    render(<EvalsTabView evals={runs} />);

    expect(new Set(runs.map((ev) => ev.id)).size).toBe(times.length);
    const displayed = screen.getAllByTestId("eval-run-time");
    expect(displayed).toHaveLength(times.length);
    displayed.forEach((time, index) => {
      const date = new Date(times[index]);
      const text = formatTraceTimestamp(date);
      expect(time).toHaveTextContent(text);
      expect(time.textContent).toMatch(
        /^[A-Z][a-z]{2} \d{2}, \d{4} \d{2}:\d{2}:\d{2} \S+$/,
      );
      expect(time).toHaveAttribute("dateTime", date.toISOString());
      expect(time).toHaveAttribute("title", text);
    });
    expect(new Set(displayed.map((time) => time.textContent)).size).toBe(
      times.length,
    );
  });

  it("keeps the full time beneath the name and inside its column", () => {
    render(<EvalsTabView evals={runs} />);

    const column = nameCell(runs[0]);
    const time = within(column).getByTestId("eval-run-time");
    expect(column).toHaveStyle({ overflow: "hidden" });
    expect(time).toHaveStyle({
      whiteSpace: "nowrap",
      fontVariantNumeric: "tabular-nums",
    });
    expect(time).not.toHaveStyle({ textOverflow: "ellipsis" });
  });

  it("does not display a time for a row with no valid run date", () => {
    render(
      <EvalsTabView
        evals={[
          { ...runs[0], created_at: undefined },
          { ...runs[1], created_at: "not a timestamp" },
        ]}
      />,
    );

    expect(screen.queryByTestId("eval-run-time")).toBeNull();
    expect(screen.getAllByText("Judge")).toHaveLength(2);
  });
});
