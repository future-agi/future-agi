import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";
import CallLogsHeaderCellRenderer from "src/sections/agents/CallLogs/CallLogsHeaderCellRenderer";
import CustomTraceHeaderRenderer from "src/sections/projects/LLMTracing/Renderers/CustomTraceHeaderRenderer";

import EvalSingleRow from "../EvalRollupSection/EvalSingleRow";
import EvalTargetGlyph from "../EvalRollupSection/EvalTargetGlyph";

describe("evaluation target labels", () => {
  it.each([
    ["span", "Span eval", "S"],
    ["trace", "Trace eval", "T"],
  ])(
    "uses words for a %s eval in the breakdown",
    (targetType, label, glyph) => {
      render(
        <EvalSingleRow
          evalRow={{ eval_name: "Judge", target_type: targetType }}
        />,
      );

      expect(screen.getByText(label, { exact: true })).toBeVisible();
      expect(
        screen.queryByText(glyph, { exact: true }),
      ).not.toBeInTheDocument();
    },
  );

  it.each([
    ["span", "Span eval"],
    ["trace", "Trace eval"],
  ])(
    "lets the metric name wrap without breaking the %s label",
    (targetType, label) => {
      const metricName = "support_resolution_precision_monitor_v23";
      render(
        <EvalSingleRow
          evalRow={{
            eval_name: metricName,
            target_type: targetType,
            aggregate: { pass: 0, fail: 1 },
          }}
        />,
      );

      expect(rulesOf(screen.getByText(metricName)).base).toMatchObject({
        "min-width": "0",
        "overflow-wrap": "anywhere",
      });
      expect(rulesOf(screen.getByText(label)).base).toMatchObject({
        "flex-shrink": "0",
        "white-space": "nowrap",
      });
      expect(screen.getByText("0 of 1 passed", { exact: true })).toBeVisible();
    },
  );

  it.each([
    ["span", "S", "Span evaluation"],
    ["trace", "T", "Trace evaluation"],
  ])(
    "gives the default %s glyph a matching title",
    (targetType, text, label) => {
      render(<EvalTargetGlyph targetType={targetType} />);

      const glyph = screen.getByLabelText(label);
      expect(glyph).toHaveTextContent(text);
      expect(glyph).toHaveAttribute("title", label);
    },
  );

  it("keeps the compact glyph in both grid headers", () => {
    render(
      <>
        <CustomTraceHeaderRenderer
          displayName="Trace judge"
          column={{
            colDef: {
              context: {
                sourceColumn: {
                  groupBy: "Evaluation Metrics",
                  targetType: "trace",
                },
              },
            },
          }}
        />
        <CallLogsHeaderCellRenderer
          displayName="Span judge"
          targetType="span"
        />
      </>,
    );

    expect(screen.getByLabelText("Trace evaluation")).toHaveTextContent(/^T$/);
    expect(screen.getByLabelText("Span evaluation")).toHaveTextContent(/^S$/);
    expect(
      screen.queryByText("Trace eval", { exact: true }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText("Span eval", { exact: true }),
    ).not.toBeInTheDocument();
  });
});
