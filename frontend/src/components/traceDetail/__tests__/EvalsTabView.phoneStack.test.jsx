import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";

import EvalsTabView from "../EvalsTabView";

const PHONE = "@media(max-width:599.95px)";
const WIDTHS_KEY = "evals-tab-col-widths:span";
const runTime = "2026-06-15T14:30:00.000Z";
const childEval = {
  id: "child-eval",
  eval_name: "Reply check",
  spanId: "child-span",
  spanName: "walk4-child-llm-answer-mx057otr",
  output_type: "pass_fail",
  result: true,
  score: 100,
};

function renderTable(evaluation, spanInView = "root-span") {
  const onSelectSpan = vi.fn();
  render(
    <EvalsTabView
      evals={[evaluation]}
      spanInView={spanInView}
      onSelectSpan={onSelectSpan}
    />,
  );
  const name = screen.getByTestId("evals-col-name-child-eval");
  const headerName = screen.getByTestId("evals-col-header-name");
  const spanLabel = screen.getByText(
    evaluation.spanId === spanInView ? "This span" : evaluation.spanName,
  );
  return {
    header: headerName.parentElement,
    name,
    row: name.parentElement,
    spanLabel,
    spanCell: spanLabel.parentElement,
    score: screen.getByTestId("eval-score-cell"),
    onSelectSpan,
  };
}

const phoneRules = (node) => ({
  ...rulesOf(node).base,
  ...rulesOf(node)[PHONE],
});

describe("Root span Evals on a phone", () => {
  afterEach(() => localStorage.removeItem(WIDTHS_KEY));

  it.each([undefined, runTime])(
    "stacks the full span and result above the inset action (run time: %s)",
    (created_at) => {
      const { header, name, row, spanLabel, spanCell, score, onSelectSpan } =
        renderTable({
          ...childEval,
          created_at,
        });
      const action = screen.getByRole("button", { name: "View span" });
      expect(spanLabel).toBeVisible();
      expect(score).toHaveTextContent("Pass");
      if (created_at) {
        const time = screen.getByTestId("eval-run-time");
        expect(time.tagName).toBe("TIME");
        expect(time).toHaveAttribute("datetime", created_at);
        expect(name).toContainElement(time);
        expect(score.parentElement).toContainElement(time);
      }
      expect.soft(phoneRules(header).display).toBe("none");
      expect.soft(phoneRules(row)).toMatchObject({
        display: "grid",
        "grid-template-areas":
          '"chevron name" ". spanname" ". score" ". action"',
        "grid-template-columns": "20px minmax(0,1fr)",
        "box-sizing": "border-box",
        "min-width": "0",
        width: "100%",
        "padding-left": "12px",
        "padding-right": "12px",
      });
      expect.soft(phoneRules(name)["grid-area"]).toBe("name");
      expect.soft(phoneRules(spanCell)["grid-area"]).toBe("spanname");
      expect.soft(phoneRules(spanLabel)).toMatchObject({
        "overflow-wrap": "anywhere",
        "-webkit-line-clamp": "3",
      });
      // "span" is a CSS grid keyword: a grid area with that name is dropped
      // by the browser and the cell falls into the chevron column.
      for (const area of phoneRules(row)["grid-template-areas"].match(
        /[a-z-]+/g,
      )) {
        expect.soft(area).not.toBe("span");
      }
      expect.soft(phoneRules(score)["grid-area"]).toBe("score");
      const actionRules = phoneRules(action.parentElement);
      expect.soft(actionRules.position).not.toBe("sticky");
      expect.soft(actionRules).toMatchObject({
        "grid-area": "action",
        "justify-content": "flex-start",
      });
      expect.soft(phoneRules(action)).toMatchObject({
        width: "100%",
        "min-height": "44px",
      });
      fireEvent.click(action);
      expect(onSelectSpan).toHaveBeenCalledWith(childEval.spanId);
    },
  );

  it("keeps the resized desktop columns but does not impose their width on phones", () => {
    localStorage.setItem(
      WIDTHS_KEY,
      JSON.stringify({ name: 340, score: 90, span: 185 }),
    );
    const { header, name, row, score, spanLabel, spanCell } =
      renderTable(childEval);
    const action = screen.getByRole("button", {
      name: "View span",
    }).parentElement;

    expect(rulesOf(header).base).toMatchObject({
      display: "flex",
      position: "sticky",
      "min-width": "749px",
    });
    expect(rulesOf(row).base.display).toBe("flex");
    expect(rulesOf(name).base.width).toBe("340px");
    expect(rulesOf(score).base.width).toBe("90px");
    expect(rulesOf(spanLabel).base).toMatchObject({
      "overflow-wrap": "anywhere",
      "-webkit-line-clamp": "3",
    });
    expect(rulesOf(spanCell).base.width).toBe("185px");
    expect(rulesOf(action).base["justify-content"]).toBe("flex-end");
    expect(screen.getByTestId("evals-col-header-action")).toHaveTextContent(
      "Action",
    );
    fireEvent.mouseDown(screen.getByTestId("evals-col-resize-name"), {
      clientX: 100,
    });
    fireEvent.mouseMove(document, { clientX: 125 });
    fireEvent.mouseUp(document);
    expect(rulesOf(name).base.width).toBe("105px");
    expect(JSON.parse(localStorage.getItem(WIDTHS_KEY)).name).toBe(105);
    expect(phoneRules(row)["min-width"]).toBe("0");
  });

  it("stacks the child table without an action", () => {
    const { header, row, spanLabel } = renderTable(childEval, childEval.spanId);

    expect(spanLabel).toBeVisible();
    expect(screen.queryByRole("button", { name: "View span" })).toBeNull();
    expect(phoneRules(header).display).toBe("none");
    expect(phoneRules(row)).toMatchObject({
      display: "grid",
      "grid-template-areas": '"chevron name" ". spanname" ". score" ". action"',
      "min-width": "0",
    });
  });
});
