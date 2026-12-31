import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, within } from "src/utils/test-utils";
import FilterPanel from "./FilterPanel";

vi.mock("../hooks/useAvailableModels", () => ({
  useAvailableModels: () => [],
}));

vi.mock("./hooks/useMetadataValues", () => ({
  default: () => ({ data: { application: [], service: [], tags: [] } }),
}));

// Each field is labelled by its own TextField label; the field is the form
// control around that label (input, chips and helper text).
const field = (label) =>
  screen
    .getAllByText(label)
    .find((el) => el.tagName === "LABEL")
    .closest(".MuiFormControl-root");

// The request-logs API filters on each of them (agentcc/views/request_log.py
// _apply_filters).
describe("FilterPanel fields", () => {
  it("offers Run, Agent, Step, Error class, Policy variant and Category in this build", () => {
    render(
      <FilterPanel open onClose={vi.fn()} filters={{}} onApply={vi.fn()} />,
    );
    for (const label of [
      "Billing mode",
      "Run ID",
      "Agent ID",
      "Step",
      "Error class",
      "Policy variant",
      "Category",
    ]) {
      expect(
        screen.getByText(label, { selector: "label, h3" }),
        label,
      ).toBeInTheDocument();
    }
    const note = screen.getByText(/search the last 30 days unless you choose/);
    expect(note).toHaveTextContent(
      /the Messages, Responses, text completion, Gemini, image and audio APIs record no agent or step/,
    );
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

  // The gateway stamps the variant on every request of an organization, and a
  // staged rollout is set in the org's routing config, so the field works
  // without the Policies page.
  it("picks a policy variant and keeps one from the URL on Apply", async () => {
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
    const variant = within(field("Policy variant")).getByRole("combobox");
    expect(variant).toHaveTextContent("Stable");
    await user.click(screen.getByRole("button", { name: "Apply" }));
    expect(onApply).toHaveBeenLastCalledWith({ policyVariant: "stable" });
    await user.click(variant);
    await user.click(screen.getByRole("option", { name: "Candidate" }));
    await user.click(screen.getByRole("button", { name: "Apply" }));
    expect(onApply).toHaveBeenLastCalledWith({ policyVariant: "candidate" });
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
