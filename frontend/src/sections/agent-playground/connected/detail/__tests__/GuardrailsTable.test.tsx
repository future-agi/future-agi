import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import GuardrailsTable from "../GuardrailsTable";
import { guardrailRowsFor } from "../guardrailRows";

const MUST_PASS = {
  total: 9,
  environments: [
    { id: "env-1", name: "Checkout QA", count: 6 },
    { id: "env-2", name: "Refund Policy", count: 3 },
    { id: "env-3", name: "Smoke", count: 0 },
  ],
};

describe("guardrailRowsFor", () => {
  it("derives rule, applies to and state in plain words", () => {
    const rows = guardrailRowsFor({
      modelMode: "locked",
      currentModel: "openai/gpt-4o-mini",
      mustPass: MUST_PASS,
    });

    expect(rows.map((row) => row.id)).toEqual(["model", "must-pass"]);
    expect(rows[0]).toMatchObject({
      rule: "Model",
      summary: "Stays openai/gpt-4o-mini",
      appliesTo: "Model switches",
    });
    // Only environments that mark a must-pass scenario count.
    expect(rows[1]).toMatchObject({
      rule: "Must-pass scenarios",
      summary: "9 across 2 environments — any that breaks disqualifies",
      appliesTo: "2 environments",
    });
  });

  it("describes the approved-list mode and an agent with no environments", () => {
    const [model, mustPass] = guardrailRowsFor({
      modelMode: "approved",
      currentModel: null,
      mustPass: null,
    });

    expect(model.summary).toBe("May switch to an approved model");
    expect(mustPass).toMatchObject({
      summary: "None marked yet",
      appliesTo: "No environments yet",
    });
  });
});

// jsdom does not apply media queries, so read the display the element's own
// class is given at each breakpoint from the injected styles.
function displayByBreakpoint(element: HTMLElement) {
  const css = Array.from(document.querySelectorAll("style"))
    .map((style) => style.textContent ?? "")
    .join("");
  const found: Record<string, string> = {};
  element.classList.forEach((name) => {
    const rule = new RegExp(
      `@media \\(min-width:(\\d+)px\\)\\{\\.${name}\\{[^}]*?display:([a-z-]+)`,
      "g",
    );
    for (const match of css.matchAll(rule)) found[match[1]] = match[2];
  });
  return found;
}

describe("GuardrailsTable", () => {
  const rows = guardrailRowsFor({
    modelMode: "locked",
    currentModel: "openai/gpt-4o-mini",
    mustPass: MUST_PASS,
  });
  const stateText = (row: { id: string }) =>
    row.id === "model" ? "Locked" : "9 marked";

  it("renders a labelled table with Rule, Applies to and State columns", () => {
    render(<GuardrailsTable rows={rows} renderState={stateText} />);

    const table = screen.getByRole("table", { name: "Guardrails" });
    const headers = within(table)
      .getAllByRole("columnheader")
      .map((cell) => cell.textContent);
    expect(headers).toEqual(["Rule", "Applies to", "State"]);

    const modelRow = screen.getByTestId("guardrail-row-model");
    expect(
      within(modelRow).getByRole("rowheader", { name: /Model/ }),
    ).toBeInTheDocument();
    const modelCells = within(modelRow).getAllByRole("cell");
    expect(modelCells[0]).toHaveTextContent("Model switches");
    expect(modelCells[1]).toHaveTextContent("Locked");

    const mustPassRow = screen.getByTestId("guardrail-row-must-pass");
    const mustPassCells = within(mustPassRow).getAllByRole("cell");
    expect(mustPassCells[0]).toHaveTextContent("2 environments");
    expect(mustPassCells[1]).toHaveTextContent("9 marked");
  });

  it("folds Applies to under the rule name where the table is narrow", () => {
    render(<GuardrailsTable rows={rows} renderState={stateText} />);

    // Shown as a column from sm, but not from md up to lg: there the side nav
    // and the section title column leave the Rule column too little room.
    const column = {
      "0": "none",
      "600": "table-cell",
      "900": "none",
      "1200": "table-cell",
    };
    const folded = {
      "0": "block",
      "600": "none",
      "900": "block",
      "1200": "none",
    };

    const header = screen.getByRole("columnheader", { name: "Applies to" });
    expect(displayByBreakpoint(header)).toEqual(column);
    for (const row of rows) {
      const cell = within(
        screen.getByTestId(`guardrail-row-${row.id}`),
      ).getAllByRole("cell")[0];
      expect(cell).toHaveTextContent(row.appliesTo);
      expect(displayByBreakpoint(cell)).toEqual(column);

      const line = screen.getByTestId(`guardrail-applies-to-folded-${row.id}`);
      expect(line).toHaveTextContent(`Applies to: ${row.appliesTo}`);
      expect(displayByBreakpoint(line)).toEqual(folded);
    }
  });

  it("puts each row's State control in its State cell, with a detail row under it", async () => {
    const user = userEvent.setup();
    const onToggle = vi.fn();
    render(
      <GuardrailsTable
        rows={rows}
        renderState={(row) => (
          <button type="button" onClick={() => onToggle(row.id)}>
            {`${row.rule} control`}
          </button>
        )}
        renderDetail={(row) =>
          row.id === "must-pass" ? <span>Environment list</span> : null
        }
      />,
    );

    const modelCells = within(
      screen.getByTestId("guardrail-row-model"),
    ).getAllByRole("cell");
    const control = within(modelCells[1]).getByRole("button", {
      name: "Model control",
    });
    await user.click(control);
    expect(onToggle).toHaveBeenCalledWith("model");

    expect(screen.getByTestId("guardrail-detail-must-pass")).toHaveTextContent(
      "Environment list",
    );
    expect(screen.queryByTestId("guardrail-detail-model")).toBeNull();
  });
});
