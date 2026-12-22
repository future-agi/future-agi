import React from "react";
import { describe, it, expect } from "vitest";
import { render, screen } from "src/utils/test-utils";

import SavedEvalsList from "../SavedEvalsList";

const row = (overrides) => ({
  id: "e1",
  name: "toxicity",
  eval_type: "llm",
  template_name: "toxicity",
  mapping: { output: "model_output" },
  eval_required_keys: ["output"],
  ...overrides,
});

const renderList = (evals) =>
  render(<SavedEvalsList evals={evals} allColumns={[]} />);

describe("SavedEvalsList — judge model on the collapsed row", () => {
  it("shows the model an LLM-as-judge eval was added with", () => {
    renderList([row({ model: "gpt-4o-mini" })]);
    const model = screen.getByTestId("saved-eval-judge-model");
    expect(model).toHaveTextContent("gpt-4o-mini");
    expect(model).toHaveAttribute("aria-label", "Judge model: gpt-4o-mini");
  });

  it("shows the model for an agent eval", () => {
    renderList([row({ eval_type: "agent", model: "claude-sonnet-4" })]);
    expect(screen.getByTestId("saved-eval-judge-model")).toHaveTextContent(
      "claude-sonnet-4",
    );
  });

  it("shows nothing when the eval has no model", () => {
    renderList([row({ model: null }), row({ id: "e2", model: "   " })]);
    expect(screen.queryByTestId("saved-eval-judge-model")).toBeNull();
  });

  it("shows nothing for a code eval or a composite", () => {
    renderList([
      row({ eval_type: "code", model: "gpt-4o-mini" }),
      row({ id: "e2", template_type: "composite", model: "gpt-4o-mini" }),
    ]);
    expect(screen.queryByTestId("saved-eval-judge-model")).toBeNull();
  });
});
