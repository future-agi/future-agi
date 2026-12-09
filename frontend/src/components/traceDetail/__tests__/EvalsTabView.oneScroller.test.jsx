import React from "react";
import { describe, expect, it } from "vitest";
import { rulesOf } from "src/utils/__tests__/styleRules";
import { render, screen } from "src/utils/test-utils";
import EvalsTabView from "../EvalsTabView";

const SM_UP = "@media(min-width:600px)";

function renderTable() {
  render(<EvalsTabView evals={[{ id: "e1", eval_name: "Reply check" }]} />);
  const scroller = screen.getByTestId("evals-table-scroller");
  return {
    column: scroller.parentElement,
    scroller,
    header: screen.getByTestId("evals-col-header-name").parentElement,
  };
}

describe("Evals table scrolling", () => {
  it("lets the column and table grow with their content on phones", () => {
    const { column, scroller } = renderTable();
    expect.soft(rulesOf(column).base.height).toBe("auto");
    expect(rulesOf(scroller).base).toMatchObject({
      overflow: "visible",
      flex: "none",
    });
  });

  it("keeps the desktop table scrollable with a sticky column header", () => {
    const { column, scroller, header } = renderTable();
    expect.soft(rulesOf(column)[SM_UP]?.height).toBe("100%");
    expect.soft(rulesOf(scroller)[SM_UP]).toMatchObject({
      overflow: "auto",
      flex: "1",
    });
    expect(rulesOf(header).base).toMatchObject({
      display: "flex",
      position: "sticky",
      top: "0",
      "z-index": "1",
    });
  });
});
