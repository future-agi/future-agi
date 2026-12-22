/* eslint-disable react/prop-types */
import React from "react";
import { describe, it, expect } from "vitest";
import { render, screen } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import EvalResultRenderer from "../renderers/EvalResultRenderer";
import { evalResultOf } from "../renderers/evalResult";
import { portRendererName, resolvePortRenderer } from "../renderers";
import { EVAL_TEMPLATE } from "./evalFixtures";

const Default = ({ value }) => (
  <div data-testid="default-view">{JSON.stringify(value)}</div>
);
const runOutput = EVAL_TEMPLATE.presentation.run_output;
const port = { port_display_name: "is_json" };

const renderResult = (value) =>
  render(<EvalResultRenderer value={value} port={port} Default={Default} />);

describe("eval-result renderer", () => {
  it("is what the eval template names for evaluator ports, passthrough hidden", () => {
    expect(runOutput.layout).toBe("columns");
    expect(resolvePortRenderer(portRendererName(runOutput, "is_json"))).toBe(
      EvalResultRenderer,
    );
    expect(portRendererName(runOutput, "passthrough")).toBe("hidden");
  });

  it("shows a pass/fail eval as Pass in a passing cell, the reason on hover", async () => {
    renderResult({ output: true, reason: "Valid JSON.", passed: true });
    const cell = screen.getByTestId("eval-result");
    expect(cell).toHaveTextContent("Pass");
    expect(cell).toHaveAttribute("data-passed", "true");
    await userEvent.hover(cell);
    expect(await screen.findByText("Valid JSON.")).toBeInTheDocument();
  });

  it("reads a JSON payload and shows a failing score as a percentage", () => {
    renderResult(
      JSON.stringify({ output: 0.2, reason: "Too rude.", passed: false }),
    );
    const cell = screen.getByTestId("eval-result");
    expect(cell).toHaveTextContent("20%");
    expect(cell).toHaveAttribute("data-passed", "false");
  });

  it("shows Fail for a failed pass/fail eval", () => {
    renderResult({ output: false, reason: "", passed: false });
    expect(screen.getByTestId("eval-result")).toHaveTextContent("Fail");
  });

  it("keeps an ungraded result neutral", () => {
    renderResult({ output: { choice: "B" }, reason: null, passed: null });
    const cell = screen.getByTestId("eval-result");
    expect(cell).toHaveTextContent('{"choice":"B"}');
    expect(cell).toHaveAttribute("data-passed", "null");
  });

  it.each([["plain text"], [{ answer: 1 }], ["{not json"], [null]])(
    "falls back to the default view for %j",
    (value) => {
      renderResult(value);
      expect(screen.getByTestId("default-view")).toBeInTheDocument();
      expect(evalResultOf(value)).toBeNull();
    },
  );
});
