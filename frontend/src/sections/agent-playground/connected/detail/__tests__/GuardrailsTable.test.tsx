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
      state: "Locked",
    });
    // Only environments that mark a must-pass scenario count.
    expect(rows[1]).toMatchObject({
      rule: "Must-pass scenarios",
      summary: "9 across 2 environments — any that breaks disqualifies",
      appliesTo: "2 environments",
      state: "9 marked",
    });
  });

  it("describes the approved-list mode and an agent with no environments", () => {
    const [model, mustPass] = guardrailRowsFor({
      modelMode: "approved",
      currentModel: null,
      mustPass: null,
    });

    expect(model.summary).toBe("May switch to an approved model");
    expect(model.state).toBe("Approved list");
    expect(mustPass).toMatchObject({
      summary: "None marked yet",
      appliesTo: "No environments yet",
      state: "None marked",
    });
  });
});

describe("GuardrailsTable", () => {
  const rows = guardrailRowsFor({
    modelMode: "locked",
    currentModel: "openai/gpt-4o-mini",
    mustPass: MUST_PASS,
  });

  it("renders a labelled table with Rule, Applies to and State columns", () => {
    render(<GuardrailsTable rows={rows} />);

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

  it("renders a custom state cell and a detail row under its row", () => {
    render(
      <GuardrailsTable
        rows={rows}
        renderState={(row) => (
          <button type="button">{row.state} control</button>
        )}
        renderDetail={(row) =>
          row.id === "must-pass" ? <span>Environment list</span> : null
        }
      />,
    );

    expect(
      screen.getByRole("button", { name: "Locked control" }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("guardrail-detail-must-pass")).toHaveTextContent(
      "Environment list",
    );
    expect(screen.queryByTestId("guardrail-detail-model")).toBeNull();
  });

  it("shows the loading state under the header", () => {
    render(<GuardrailsTable rows={rows} loading />);

    expect(screen.getAllByRole("columnheader")).toHaveLength(3);
    expect(
      screen.getByRole("progressbar", { name: "Loading guardrails" }),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("guardrail-row-model")).toBeNull();
  });

  it("shows the error state with a working Retry", async () => {
    const user = userEvent.setup();
    const onRetry = vi.fn();
    render(
      <GuardrailsTable rows={rows} error="Network error" onRetry={onRetry} />,
    );

    expect(screen.getByText("Couldn't load guardrails")).toBeInTheDocument();
    expect(screen.getByText("Network error")).toBeInTheDocument();
    expect(screen.queryByTestId("guardrail-row-model")).toBeNull();

    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalledTimes(1);
  });

  it("shows the empty state when there are no rules", () => {
    render(<GuardrailsTable rows={[]} />);

    expect(screen.getByText("No guardrails yet")).toBeInTheDocument();
    expect(screen.getAllByRole("columnheader")).toHaveLength(3);
  });
});
