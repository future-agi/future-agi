import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";

import EvalsTabView, { collectAllEvalsFromEntry } from "../EvalsTabView";

const PHONE = "@media(max-width:599.95px)";
const metricName = "walk28-judge-mwzpv68j";
const child = {
  observation_span: { id: "child-span", name: "agent.step" },
  eval_scores: [
    {
      eval_name: metricName,
      output_type: "pass_fail",
      result: true,
      score: 100,
    },
  ],
};

function renderGrid(entry) {
  return render(
    <EvalsTabView
      evals={collectAllEvalsFromEntry(entry)}
      spanInView={entry.observation_span.id}
      onSelectSpan={vi.fn()}
    />,
  );
}

describe("Span Evals grid fit", () => {
  it("lets the full metric name break across two lines at all widths", () => {
    renderGrid(child);

    const name = screen.getByText(metricName);
    expect(name).not.toHaveStyle({ whiteSpace: "nowrap" });
    expect(rulesOf(name).base).toMatchObject({
      display: "-webkit-box",
      "-webkit-box-orient": "vertical",
      "-webkit-line-clamp": "2",
      overflow: "hidden",
      "overflow-wrap": "anywhere",
    });
    expect(name).toHaveAttribute("aria-label", metricName);
  });

  it("shows the full metric name on hover when it exceeds the two lines", async () => {
    const longName = `${metricName}-very-long-synthetic-metric-identifier`;
    renderGrid({
      ...child,
      eval_scores: [{ ...child.eval_scores[0], eval_name: longName }],
    });

    const name = screen.getByText(longName);
    // jsdom does not lay out text. Simulate a clamp that clips only vertically.
    Object.defineProperties(name, {
      scrollHeight: { value: 54 },
      clientHeight: { value: 36 },
    });
    fireEvent.mouseEnter(name);

    expect(await screen.findByRole("tooltip")).toHaveTextContent(longName);
  });

  it.each([undefined, "2026-11-24T04:38:00Z"])(
    "keeps View span on the root grid without pinning it over the Span column on phones (run time: %s)",
    (created_at) => {
      renderGrid({
        observation_span: { id: "root-span", name: "agent" },
        children: [
          {
            ...child,
            eval_scores: [{ ...child.eval_scores[0], created_at }],
          },
        ],
      });

      const [header, rowAction] = screen.getAllByTestId("eval-actions-column");
      expect(within(header).getByText("Action")).toBeInTheDocument();
      expect(
        within(rowAction).getByRole("button", { name: "View span" }),
      ).toBeEnabled();
      // Phones stack each row, so the column header row is hidden and the
      // action is laid out in the row instead of drawn over the Span cell.
      expect(rulesOf(header.parentElement)[PHONE]?.display).toBe("none");
      expect(rulesOf(rowAction)[PHONE]?.position).not.toBe("sticky");
      expect(rulesOf(rowAction)[PHONE]?.["grid-area"]).toBe("action");
      expect(screen.getByText("agent.step")).toBeInTheDocument();
    },
  );

  it("keeps the Action column and View span off the child grid", () => {
    renderGrid(child);

    expect(screen.queryByTestId("evals-col-header-action")).toBeNull();
    expect(screen.queryByTestId("eval-actions-column")).toBeNull();
    expect(screen.queryByRole("button", { name: "View span" })).toBeNull();
  });
});
