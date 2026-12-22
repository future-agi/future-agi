import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, within } from "src/utils/test-utils";
import FilterPanel from "./FilterPanel";

// Model and Provider offer the values the gateway knows (its configured
// models and providers) to pick, like Application and Service do, and still
// take a typed name.

vi.mock("../hooks/useAvailableModels", () => ({
  useAvailableModels: () => ["claude-3-opus", "gpt-4o"],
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
const fieldInput = (label) => within(field(label)).getByRole("combobox");

const renderPanel = (props = {}) => {
  const onApply = vi.fn();
  render(
    <FilterPanel
      open
      onClose={vi.fn()}
      filters={{}}
      onApply={onApply}
      managedOffered={false}
      {...props}
    />,
  );
  return onApply;
};

describe("FilterPanel Model and Provider pickers", () => {
  it("offers the known models to pick, more than one, and applies them", async () => {
    const user = userEvent.setup();
    const onApply = renderPanel();

    expect(field("Model")).not.toHaveTextContent("Comma-separated");
    await user.click(fieldInput("Model"));
    await user.click(screen.getByRole("option", { name: "gpt-4o" }));
    await user.click(screen.getByRole("option", { name: "claude-3-opus" }));
    await user.click(screen.getByRole("button", { name: "Apply" }));

    expect(onApply).toHaveBeenCalledWith({ model: "gpt-4o,claude-3-opus" });
  });

  it("offers the gateway's providers to pick", async () => {
    const user = userEvent.setup();
    const onApply = renderPanel({ providerOptions: ["anthropic", "openai"] });

    expect(field("Provider")).not.toHaveTextContent("Comma-separated");
    await user.click(fieldInput("Provider"));
    await user.click(screen.getByRole("option", { name: "openai" }));
    await user.click(screen.getByRole("button", { name: "Apply" }));

    expect(onApply).toHaveBeenCalledWith({ provider: "openai" });
  });

  it("still takes a model name typed in", async () => {
    const user = userEvent.setup();
    const onApply = renderPanel();

    await user.type(fieldInput("Model"), "my-model");
    await user.click(screen.getByRole("button", { name: "Apply" }));

    expect(onApply).toHaveBeenCalledWith({ model: "my-model" });
  });
});
