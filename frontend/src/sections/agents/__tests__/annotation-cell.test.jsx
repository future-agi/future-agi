import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { generateAnnotationColumnsForTracing } from "../../projects/LLMTracing/common";
import { getSessionListColumnDef } from "../../projects/SessionsView/common";

const ID = "label-1";
const ANNOTATORS = {
  asha: { user_id: "asha", user_name: "Asha" },
  None: { user_id: "None", user_name: "Unknown" },
};

const drawCell = (column, row) => {
  const params = { data: { [ID]: row }, colDef: column };
  const Cell = column.cellRenderer;
  return render(
    <Cell
      {...column.cellRendererParams}
      data={params.data}
      value={column.valueGetter(params)}
    />,
  );
};

const traceColumns = (type, expanded = []) =>
  generateAnnotationColumnsForTracing(
    [
      {
        id: ID,
        name: "What went wrong",
        groupBy: "Annotation Metrics",
        annotationLabelType: type,
        settings: {},
        annotators: ANNOTATORS,
      },
    ],
    expanded,
  );

describe("annotation cells of the lists", () => {
  it("draws what a person and what an end user wrote, each in their column", () => {
    const row = {
      score: "Too short",
      annotators: {
        asha: { ...ANNOTATORS.asha, value: "Too long" },
        None: { ...ANNOTATORS.None, value: "Too short" },
      },
    };
    const [asha, nobody] = traceColumns("text");
    drawCell(asha, row);
    expect(screen.getByText("Too long")).toBeInTheDocument();
    drawCell(nobody, row);
    expect(screen.getByText("Too short")).toBeInTheDocument();
  });

  it("writes an average beside the stars, and of how many answers it is", () => {
    drawCell(traceColumns("star")[0], { score: 5 / 3, count: 3 });
    expect(screen.getByText("1.67 (3)")).toBeInTheDocument();
  });

  it("draws one whole star rating as stars alone", () => {
    const { container } = drawCell(traceColumns("star")[0], {
      score: 4,
      count: 1,
    });
    expect(container).toHaveTextContent(/^$/);
  });

  it("keeps the decimals of a number score", () => {
    drawCell(traceColumns("numeric")[0], { score: 0.7, count: 1 });
    expect(screen.getByText("0.7")).toBeInTheDocument();
    drawCell(traceColumns("numeric", [ID])[0], { score: 4.6666, count: 3 });
    expect(screen.getByText("4.67 (3)")).toBeInTheDocument();
  });

  // React stops drawing the whole list at an object given to it as a text.
  const stored = { value: "Too long" };
  const written = '{"value":"Too long"}';

  it("writes out an object where a text was expected", () => {
    const row = {
      score: stored,
      annotators: { asha: { ...ANNOTATORS.asha, value: stored } },
    };
    drawCell(traceColumns("text")[0], row);
    expect(screen.getByText(written)).toBeInTheDocument();
  });

  it("writes out an object where a number was expected", () => {
    drawCell(traceColumns("numeric")[0], { score: stored });
    expect(screen.getByText(written)).toBeInTheDocument();
  });

  it("writes out an object among the chosen options", () => {
    const [counts] = traceColumns("categorical");
    drawCell(counts, { Correct: stored });
    expect(screen.getByText(written)).toBeInTheDocument();
    const [, asha] = traceColumns("categorical", [ID]);
    drawCell(asha, {
      Correct: 1,
      annotators: { asha: { ...ANNOTATORS.asha, value: ["Correct", stored] } },
    });
    expect(screen.getAllByText("Correct")).toHaveLength(2);
    expect(screen.getAllByText(written)).toHaveLength(2);
  });

  it("writes out an object in the list of sessions", () => {
    const column = getSessionListColumnDef({
      id: ID,
      name: "What went wrong",
      groupBy: "Annotation Metrics",
      annotationLabelType: "text",
      isVisible: true,
    });
    drawCell(column, { score: stored, annotators: {} });
    expect(screen.getByText(written)).toBeInTheDocument();
  });
});
