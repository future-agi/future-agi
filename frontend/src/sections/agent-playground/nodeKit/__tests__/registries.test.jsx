/* eslint-disable react/prop-types */
import React from "react";
import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, fireEvent } from "src/utils/test-utils";
import logger from "src/utils/logger";
import {
  defaultWidgetFor,
  registerWidget,
  resolveWidget,
  unregisterWidget,
} from "../widgets";
import { registerAction, resolveActions, unregisterAction } from "../actions";
import {
  portRendererName,
  registerPortRenderer,
  registerSummaryRenderer,
  resolvePortRenderer,
  resolveSummaryRenderer,
  unregisterRenderer,
} from "../renderers";
import {
  CollapsedRenderer,
  JsonRenderer,
  TextRenderer,
} from "../renderers/builtins";

vi.mock("src/utils/logger", () => ({
  default: { warn: vi.fn(), error: vi.fn(), info: vi.fn(), debug: vi.fn() },
}));

afterEach(() => {
  unregisterWidget("custom");
  unregisterAction("ai-generate-code");
  unregisterRenderer("eval-result");
  unregisterRenderer("branch-taken");
});

describe("widget registry", () => {
  it("picks the built-in widget for each schema type", () => {
    expect(defaultWidgetFor({ enum: ["a"] })).toBe("select");
    expect(defaultWidgetFor({ type: "boolean" })).toBe("switch");
    expect(defaultWidgetFor({ type: "integer" })).toBe("number");
    expect(defaultWidgetFor({ type: "number" })).toBe("number");
    expect(defaultWidgetFor({ type: "string" })).toBe("text");
    expect(defaultWidgetFor({ type: "object", properties: { a: {} } })).toBe(
      "group",
    );
    expect(defaultWidgetFor({ type: "object" })).toBe("json");
    expect(defaultWidgetFor({ type: "array", items: { type: "string" } })).toBe(
      "list",
    );
    expect(defaultWidgetFor({ type: "array" })).toBe("json");
  });

  it("falls back for an unknown widget and warns once", () => {
    const first = resolveWidget("rich-text-editor", { type: "string" });
    const again = resolveWidget("rich-text-editor", { type: "string" });
    expect(first.name).toBe("textarea");
    expect(first.Component).toBeTypeOf("function");
    expect(again.name).toBe("textarea");
    expect(logger.warn).toHaveBeenCalledTimes(1);
    expect(resolveWidget("mystery", { type: "integer" }).name).toBe("number");
  });

  it("resolves structural, built-in and registered widgets", () => {
    expect(resolveWidget("list", { type: "array" })).toEqual({
      name: "list",
      Component: null,
      structural: true,
    });
    expect(resolveWidget(undefined, { type: "boolean" }).name).toBe("switch");
    expect(resolveWidget("toString", { type: "string" }).name).toBe("textarea");
    const Custom = () => null;
    registerWidget("custom", Custom);
    expect(resolveWidget("custom", {}).Component).toBe(Custom);
    registerWidget("", Custom);
    expect(resolveWidget("", { type: "string" }).name).toBe("text");
  });
});

describe("action registry", () => {
  it("returns known actions only", () => {
    const Action = () => null;
    registerAction("ai-generate-code", Action);
    expect(resolveActions(["ai-generate-code", "unknown"])).toEqual([
      { name: "ai-generate-code", Component: Action },
    ]);
    expect(resolveActions("ai-generate-code")).toEqual([]);
    unregisterAction("ai-generate-code");
    expect(resolveActions(["ai-generate-code"])).toEqual([]);
  });
});

describe("run-output renderers", () => {
  it("picks the port renderer, then *, then json", () => {
    const runOutput = {
      ports: { body: "json", status: "text", "*": "collapsed" },
    };
    expect(portRendererName(runOutput, "status")).toBe("text");
    expect(portRendererName(runOutput, "other")).toBe("collapsed");
    expect(portRendererName({ ports: { a: 1 } }, "a")).toBe("json");
    expect(portRendererName(null, "a")).toBe("json");
    expect(portRendererName({ ports: [] }, "a")).toBe("json");
  });

  it("resolves unknown renderer names to json", () => {
    expect(resolvePortRenderer("unknown")).toBe(JsonRenderer);
    expect(resolvePortRenderer("text")).toBe(TextRenderer);
    expect(resolvePortRenderer("collapsed")).toBe(CollapsedRenderer);
    const EvalResult = () => null;
    registerPortRenderer("eval-result", EvalResult);
    expect(resolvePortRenderer("eval-result")).toBe(EvalResult);
    unregisterRenderer("json");
    expect(resolvePortRenderer("json")).toBe(JsonRenderer);
  });

  it("resolves summary renderers, unknown → none", () => {
    expect(resolveSummaryRenderer({ summary: "branch-taken" })).toBeNull();
    const Summary = () => null;
    registerSummaryRenderer("branch-taken", Summary);
    expect(resolveSummaryRenderer({ summary: "branch-taken" })).toBe(Summary);
    expect(resolveSummaryRenderer(null)).toBeNull();
  });

  it("renders text, json and collapsed values as text", () => {
    const Default = ({ value }) => (
      <div data-testid="default">{JSON.stringify(value)}</div>
    );
    const { rerender } = render(
      <TextRenderer value="<b>hi</b>" Default={Default} />,
    );
    expect(screen.getByText("<b>hi</b>")).toBeInTheDocument();
    rerender(<TextRenderer value={{ a: 1 }} Default={Default} />);
    expect(screen.getByText(/"a": 1/)).toBeInTheDocument();
    rerender(<TextRenderer value={null} Default={Default} />);
    rerender(<JsonRenderer value={{ b: 2 }} Default={Default} />);
    expect(screen.getByTestId("default")).toHaveTextContent('{"b":2}');
    rerender(<CollapsedRenderer value={{ c: 3 }} Default={Default} />);
    expect(screen.queryByTestId("default")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Show value" }));
    expect(screen.getByTestId("default")).toHaveTextContent('{"c":3}');
    fireEvent.click(screen.getByRole("button", { name: "Hide value" }));
    expect(screen.queryByTestId("default")).not.toBeInTheDocument();
  });
});
