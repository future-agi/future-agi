import React from "react";
import { Box } from "@mui/material";
import EvalCellRenderer from "src/sections/test-detail/CellRenderers/EvalCellRenderer";
import EvaluationCell from "src/sections/projects/LLMTracing/Renderers/EvaluationCell";
import { evalColumnMinWidth } from "src/sections/projects/LLMTracing/evalCellModel";
import CallLogsHeaderCellRenderer from "./CallLogsHeaderCellRenderer";
import withVoiceQuickFilter from "./withVoiceQuickFilter";

export const generateEvalColumnsFromConfig = (items = []) => {
  if (!items.length) return [];

  // Return flat columns (not grouped). AG Grid column groups in this
  // project were being silently dropped — flattening sidesteps that and
  // matches how the `list_spans_observe` trace list renders eval columns.
  return items.map((item) => {
    const evalId = item.id;
    const displayName = item.name?.replace(/_/g, " ") || evalId;
    const isReason = item.source_field === "reason";
    const dataKey = isReason ? item.parent_eval_id : evalId;

    // CHOICES evals render one column per choice (id `${configId}**${choice}`)
    // carrying the per-choice percentage as a FLAT row key — the same contract
    // list_traces_of_session uses. Nested `eval_outputs` is keyed by config id
    // and never matches a per-choice column id, so read the flat key directly.
    if (evalId.includes("**")) {
      return {
        headerName: displayName,
        field: evalId,
        flex: 1,
        minWidth: 140,
        hide: item.is_visible === false,
        headerComponent: CallLogsHeaderCellRenderer,
        headerComponentParams: { displayName, targetType: item.target_type },
        valueGetter: (params) => {
          const v = params.data?.[evalId];
          return v === null || v === undefined || v === "" ? null : Number(v);
        },
        // Reuse the trace list's eval cell for identical rendering (percentage
        // + interpolated background). The per-choice value is numeric, so it
        // takes the numeric-percentage path.
        cellRenderer: (params) => (
          <EvaluationCell
            value={params.value}
            column={{
              outputType: item.output_type,
              reverseOutput: item.reverse_output,
            }}
          />
        ),
      };
    }

    // CHOICES `**` ids never resolve to an eval config, so the backend
    // returns a matches-nothing subquery (query_builders/filters.py:1423).
    const normalizedOutput = String(item.output_type || "")
      .toUpperCase()
      .replace(/[/ ]/g, "_");
    const isFilterableEval =
      !isReason && ["SCORE", "PASS_FAIL"].includes(normalizedOutput);
    const EvalCell = (params) => {
      const evalData = params?.data?.eval_outputs?.[dataKey] || {};
      if (isReason) {
        const reason = evalData?.reason;
        return (
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              height: "100%",
              width: "100%",
              padding: "4px 8px",
              color: "text.primary",
            }}
          >
            {reason || "-"}
          </Box>
        );
      }
      // Project call lists send count tiles, rendered as on the Observe lists.
      if (evalData?.counts && typeof evalData.counts === "object") {
        return (
          <EvaluationCell
            value={evalData.counts}
            column={{
              outputType: item.output_type,
              choicesMap: item.choices_map,
            }}
          />
        );
      }
      // PASS_FAIL carries a numeric pass rate — route it through the score
      // (percentage) renderer so it shows "X%" instead of the pill path,
      // which string-matches "fail" and would render 0% as a false "Pass".
      const rawType = evalData?.output_type;
      const isPassFail =
        String(rawType || "")
          .toLowerCase()
          .replace(/[/ ]/g, "_") === "pass_fail";
      return (
        <EvalCellRenderer
          value={{
            ...evalData,
            type: isPassFail ? "percentage" : rawType,
            value: evalData.output,
          }}
        />
      );
    };

    return {
      headerName: displayName,
      field: `eval_outputs.${evalId}`,
      flex: 1,
      minWidth: isReason ? 240 : evalColumnMinWidth(item, 140),
      hide: item.is_visible === false,
      headerComponent: CallLogsHeaderCellRenderer,
      headerComponentParams: {
        displayName,
        targetType: isReason ? undefined : item.target_type,
      },
      valueGetter: (params) => params.data?.eval_outputs?.[dataKey] || {},
      ...(isFilterableEval && {
        context: {
          sourceColumn: {
            id: evalId,
            name: displayName,
            groupBy: "Evaluation Metrics",
            outputType: item.output_type,
          },
        },
      }),
      cellRenderer: isFilterableEval
        ? withVoiceQuickFilter(EvalCell, (params) => {
            const output = params?.data?.eval_outputs?.[dataKey]?.output;
            if (normalizedOutput !== "PASS_FAIL") return output;
            // Only 0/100 maps to a token; an averaged rate has none.
            const rate = Number(output);
            return rate === 0 || rate === 100 ? output : null;
          })
        : EvalCell,
    };
  });
};
