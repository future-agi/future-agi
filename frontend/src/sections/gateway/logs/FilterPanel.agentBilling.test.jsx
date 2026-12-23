import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, within } from "src/utils/test-utils";
import FilterPanel from "./FilterPanel";

vi.mock("../hooks/useAvailableModels", () => ({
  useAvailableModels: () => [],
}));

vi.mock("./hooks/useMetadataValues", () => ({
  default: () => ({ data: { application: [], service: [], tags: [] } }),
}));

// The run, agent, step and error class fields are hidden in this build
// (shell/page-status.js): `asShipped` false shows them, for the tests of the
// fields themselves.
const fields = vi.hoisted(() => ({ asShipped: false }));
vi.mock("../shell/page-status", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    isLogFilterHidden: (key, value) =>
      fields.asShipped && actual.isLogFilterHidden(key, value),
  };
});

const field = (label) => screen.getByText(label).parentElement;

// The request-logs API reads billing_mode and none of the others
// (agentcc/views/request_log.py _apply_filters), so it would answer a request
// that carries one of them with every row.
describe("FilterPanel fields the API does not filter on", () => {
  beforeEach(() => {
    fields.asShipped = true;
  });
  afterEach(() => {
    fields.asShipped = false;
  });

  it("offers Billing mode, and no Run, Agent, Step, Error class or Category", () => {
    render(
      <FilterPanel open onClose={vi.fn()} filters={{}} onApply={vi.fn()} />,
    );
    expect(screen.getByText("Billing mode")).toBeInTheDocument();
    for (const label of [
      "Run ID",
      "Agent ID",
      "Step",
      "Error class",
      "Policy variant",
      "Category",
    ]) {
      expect(screen.queryByText(label), label).toBeNull();
    }
  });

  it("keeps the Denied quick filter through an unrelated edit", async () => {
    const user = userEvent.setup();
    const onApply = vi.fn();
    render(
      <FilterPanel
        open
        onClose={vi.fn()}
        filters={{ errorCategory: "denied" }}
        onApply={onApply}
      />,
    );
    await user.type(screen.getByPlaceholderText("e.g., user_123"), "user-1");
    await user.click(screen.getByRole("button", { name: "Apply" }));
    expect(onApply).toHaveBeenCalledWith({
      errorCategory: "denied",
      userId: "user-1",
    });
  });
});

describe("FilterPanel agent and billing filters", () => {
  it("keeps applied values through a reopen and Apply", async () => {
    const user = userEvent.setup();
    const onApply = vi.fn();
    const filters = {
      billingMode: "byok",
      runId: "run-7",
      agentId: "planner",
      step: "plan,act",
      policyVariant: "stable",
      errorClass: "rate_limited",
    };
    render(
      <FilterPanel
        open
        onClose={vi.fn()}
        filters={filters}
        onApply={onApply}
      />,
    );

    expect(
      within(field("Billing mode")).getByRole("combobox"),
    ).toHaveTextContent("Own key");
    expect(within(field("Step")).getByText("plan")).toBeInTheDocument();
    expect(
      within(field("Error class")).getByText("Rate limited"),
    ).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Apply" }));
    expect(onApply).toHaveBeenCalledWith(filters);
  });

  it("applies new picks as comma-separated filters", async () => {
    const user = userEvent.setup();
    const onApply = vi.fn();
    render(
      <FilterPanel open onClose={vi.fn()} filters={{}} onApply={onApply} />,
    );

    await user.click(within(field("Billing mode")).getByRole("combobox"));
    await user.click(
      screen.getByRole("option", { name: "Future AGI credits" }),
    );
    await user.type(within(field("Run ID")).getByRole("textbox"), " run-9 ");
    await user.type(within(field("Agent ID")).getByRole("textbox"), "coder");

    const step = within(field("Step")).getByRole("combobox");
    await user.click(step);
    await user.click(screen.getByRole("option", { name: "verify" }));
    await user.click(screen.getByRole("option", { name: "tool" }));

    const errorClass = within(field("Error class")).getByRole("combobox");
    await user.click(errorClass);
    await user.click(screen.getByRole("option", { name: "Timeout" }));

    await user.click(screen.getByRole("button", { name: "Apply" }));
    expect(onApply).toHaveBeenCalledWith({
      billingMode: "managed",
      runId: "run-9",
      agentId: "coder",
      step: "verify,tool",
      errorClass: "timeout",
    });
  });

  // Routing policies have no page on this console (Policies is hidden), so
  // no request can be told apart by its policy variant: the field is not
  // offered. A variant already in the URL is kept on Apply.
  it("offers no Policy variant field, and keeps one from the URL on Apply", async () => {
    const user = userEvent.setup();
    const onApply = vi.fn();
    render(
      <FilterPanel
        open
        onClose={vi.fn()}
        filters={{ policyVariant: "stable" }}
        onApply={onApply}
      />,
    );
    expect(screen.queryByText("Policy variant")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Apply" }));
    expect(onApply).toHaveBeenCalledWith({ policyVariant: "stable" });
  });

  // Managed billing is offered only when managed models are available.
  it("offers no Managed billing mode where no managed call can be listed", async () => {
    const user = userEvent.setup();
    render(
      <FilterPanel
        open
        onClose={vi.fn()}
        filters={{}}
        onApply={vi.fn()}
        managedOffered={false}
        managedLogged={false}
      />,
    );
    await user.click(within(field("Billing mode")).getByRole("combobox"));
    const options = screen.getAllByRole("option").map((o) => o.textContent);
    expect(options).toEqual(["Any", "Own key"]);
  });

  it("keeps Managed hidden when unavailable even with historical managed requests", async () => {
    const user = userEvent.setup();
    render(
      <FilterPanel
        open
        onClose={vi.fn()}
        filters={{}}
        onApply={vi.fn()}
        managedOffered={false}
        managedLogged
      />,
    );
    await user.click(within(field("Billing mode")).getByRole("combobox"));
    expect(
      screen.queryByRole("option", { name: "Future AGI credits" }),
    ).toBeNull();
  });

  it("clears them with Clear all", async () => {
    const user = userEvent.setup();
    const onApply = vi.fn();
    render(
      <FilterPanel
        open
        onClose={vi.fn()}
        filters={{ billingMode: "managed", step: "act", runId: "run-1" }}
        onApply={onApply}
      />,
    );
    await user.click(screen.getByRole("button", { name: "Clear all" }));
    await user.click(screen.getByRole("button", { name: "Apply" }));
    expect(onApply).toHaveBeenCalledWith({});
  });
});
