import React, { useContext } from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";
import EvalsTabView, { collectAllEvalsFromEntry } from "../EvalsTabView";
import { SpanInViewContext } from "../EvalRollupSection/spanInViewContext";

const row = (id, spanId, spanName) => ({
  id,
  eval_name: `Judge ${id}`,
  score: 100,
  spanId,
  spanName,
});
const rows = [row("root", "s-root", "agent"), row("child", "s-child", "llm")];
const rowOf = (id) => screen.getByTestId(`evals-col-name-${id}`).parentElement;
const viewSpanIn = (id) =>
  within(rowOf(id)).queryByRole("button", { name: "View span" });
const actionHeader = () => screen.queryByTestId("evals-col-header-action");
const headerRow = () =>
  screen.getByTestId("evals-col-header-name").parentElement;

describe("View span on the span already in view", () => {
  it("leaves the current span's Action cell empty and jumps from another span", () => {
    const onSelectSpan = vi.fn();
    const { rerender } = render(
      <EvalsTabView
        evals={rows}
        spanInView="s-root"
        onSelectSpan={onSelectSpan}
      />,
    );

    expect(viewSpanIn("root")).toBeNull();
    expect(actionHeader()).toHaveTextContent("Action");
    expect(
      within(rowOf("root")).getByTestId("eval-actions-column"),
    ).toBeEmptyDOMElement();
    expect(viewSpanIn("child")).toBeEnabled();
    fireEvent.click(viewSpanIn("child"));
    expect(onSelectSpan).toHaveBeenCalledWith("s-child");

    rerender(
      <EvalsTabView
        evals={rows}
        spanInView="s-child"
        onSelectSpan={onSelectSpan}
      />,
    );
    expect(viewSpanIn("root")).toBeEnabled();
    expect(viewSpanIn("child")).toBeNull();
  });

  it("keeps the stacked phone rows without an Action column when all rows are on the span in view", () => {
    const { rerender } = render(
      <EvalsTabView evals={rows} spanInView="s-root" onSelectSpan={vi.fn()} />,
    );
    const phone = "@media(max-width:599.95px)";
    expect(rulesOf(headerRow())[phone]?.display).toBe("none");

    rerender(
      <EvalsTabView
        evals={[row("a", "s-root", "agent"), row("b", "s-root", "agent")]}
        spanInView="s-root"
        onSelectSpan={vi.fn()}
      />,
    );

    expect(actionHeader()).toBeNull();
    expect(screen.queryByTestId("eval-actions-column")).toBeNull();
    expect(screen.queryByRole("button", { name: "View span" })).toBeNull();
    expect(screen.getByTestId("evals-col-header-span")).toBeInTheDocument();
    expect(rulesOf(headerRow())[phone]?.display).toBe("none");
    for (const id of ["a", "b"]) {
      expect(rulesOf(rowOf(id))[phone]).toMatchObject({
        display: "grid",
        "min-width": "0",
      });
    }
  });

  it("drops the Action column when no row names a span", () => {
    render(
      <EvalsTabView
        evals={[row("a"), row("b")]}
        onSelectSpan={vi.fn()}
        showSpanColumn={false}
      />,
    );

    expect(actionHeader()).toBeNull();
    expect(screen.queryByTestId("eval-actions-column")).toBeNull();
  });

  it("does not shift the columns as search filters the rows", () => {
    render(
      <EvalsTabView evals={rows} spanInView="s-root" onSelectSpan={vi.fn()} />,
    );

    fireEvent.change(screen.getByPlaceholderText("Search evals..."), {
      target: { value: "Judge root" },
    });
    expect(screen.queryByTestId("evals-col-name-child")).toBeNull();
    expect(actionHeader()).toBeInTheDocument();
  });
});

const BreakdownProbe = () => {
  const spanInView = useContext(SpanInViewContext);
  return (
    <div data-testid="breakdown-span-in-view">
      {spanInView ?? "No span in view"}
    </div>
  );
};

describe("The Evals breakdown's span in view", () => {
  it("supplies the current span even when there are no eval rows", () => {
    render(
      <EvalsTabView
        spanInView="s-root"
        renderBreakdown={() => <BreakdownProbe />}
      />,
    );

    expect(screen.getByTestId("breakdown-span-in-view")).toHaveTextContent(
      "s-root",
    );
    expect(screen.getByText("No evaluations available")).toBeVisible();
  });

  it("can use the selected entry identified by the trace collector", () => {
    const evals = collectAllEvalsFromEntry({
      observation_span: { id: "s-root" },
      eval_scores: [{ eval_name: "Judge" }],
    });
    render(
      <EvalsTabView evals={evals} renderBreakdown={() => <BreakdownProbe />} />,
    );

    expect(screen.getByTestId("breakdown-span-in-view")).toHaveTextContent(
      "s-root",
    );
  });

  it("supplies no span when the caller does not identify one", () => {
    render(
      <EvalsTabView evals={rows} renderBreakdown={() => <BreakdownProbe />} />,
    );

    expect(screen.getByTestId("breakdown-span-in-view")).toHaveTextContent(
      "No span in view",
    );
  });
});
