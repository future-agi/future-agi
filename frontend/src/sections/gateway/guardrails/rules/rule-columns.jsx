import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Link from "@mui/material/Link";
import Switch from "@mui/material/Switch";

import { GatewayStatusChip } from "../../components/frame";
import GatewayAdminOnly from "../../components/GatewayAdminOnly";
import { KIND_LABELS, STAGE_LABELS } from "../catalog";
import { EMPTY } from "../../utils/formatters";
import { actionName } from "../catalog/actions";
import { RuleCell } from "./RuleCells";
import {
  GUARDRAILS_OFF_REASON,
  NOT_ENFORCED_STATUS,
} from "../../utils/guardrailPipeline";

// Cells inside the row that act on their own carry this attribute, so a
// click on them does not also open the row (AG Grid sees the native click
// before React does, so stopPropagation cannot help).
export const ROW_ACTION = "data-row-action";

// A threshold of 0 lets a match at any score through to the action, so it
// reads as words rather than as 0.00. A check that has no threshold shows
// the empty mark.
export const ANY_SCORE = "Any score";
export function thresholdText(value) {
  if (value === null || value === undefined || value === "") return EMPTY;
  const n = Number(value);
  if (!Number.isFinite(n)) return EMPTY;
  return n === 0 ? ANY_SCORE : n.toFixed(2);
}

// A column that keeps its width and lets the Rule column take the rest.
// Each holds its header with the sort arrow, and its widest value, so the
// grid fits from about 1100 px; below that the middle columns scroll under
// the On/Status column, which stays pinned right, so the switch stays on
// screen.
const fixed = (width) => ({ width, minWidth: width, flex: 0 });

// `canEdit`: switching a rule on or off and setting one up change the
// organization's gateway config, which only an Owner or Admin may do
// (useGatewayAdmin); for anyone else both show disabled and say why.
// 850(a): while the pipeline is off, show Not enforced alongside the saved
// enabled switch, not instead of it. The stored flag is applied once on.
export function ruleColumns({
  onToggle,
  onSetUp,
  busy,
  canEdit = true,
  enforced = true,
}) {
  function StatusCell({ data }) {
    if (data.storedOnly) {
      return (
        <GatewayStatusChip
          tone={enforced && data.enabled ? "healthy" : "neutral"}
          label={!enforced ? NOT_ENFORCED_STATUS : data.enabled ? "On" : "Off"}
          showIcon={false}
        />
      );
    }
    // A check that needs an account first: a text link, not a boxed
    // button, so the column reads as one line of switches and words.
    if (data.needsSetup) {
      return (
        <GatewayAdminOnly allowed={canEdit}>
          <Link
            component="button"
            type="button"
            typography="s2"
            color="primary"
            underline="hover"
            disabled={!canEdit}
            {...{ [ROW_ACTION]: true }}
            onClick={() => onSetUp(data)}
            sx={{ verticalAlign: "middle" }}
          >
            Set up
          </Link>
        </GatewayAdminOnly>
      );
    }
    return (
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          alignItems: "flex-start",
          justifyContent: "center",
          height: "100%",
          lineHeight: 1,
          // The switch's own padding pulls it left of the header text.
          ml: -0.75,
        }}
      >
        {!enforced && (
          <Box
            component="span"
            title={GUARDRAILS_OFF_REASON}
            sx={{ display: "inline-flex" }}
          >
            <GatewayStatusChip
              tone="neutral"
              label={NOT_ENFORCED_STATUS}
              showIcon={false}
            />
          </Box>
        )}
        <GatewayAdminOnly allowed={canEdit}>
          <Switch
            size="small"
            checked={data.enabled}
            disabled={busy || !canEdit}
            // NEW: "<rule> saved on" distinguishes stored state from enforcement.
            inputProps={{
              "aria-label": `${data.label}${enforced ? " on" : " saved on"}`,
            }}
            {...{ [ROW_ACTION]: true }}
            onChange={(event) => onToggle(data, event.target.checked)}
          />
        </GatewayAdminOnly>
      </Box>
    );
  }
  StatusCell.propTypes = { data: PropTypes.object.isRequired };

  return [
    {
      field: "label",
      headerName: "Rule",
      cellRenderer: RuleCell,
      minWidth: 200,
      flex: 3,
    },
    {
      field: "kind",
      headerName: "Type",
      valueFormatter: ({ value }) => KIND_LABELS[value] || value,
      ...fixed(96),
    },
    {
      field: "stage",
      headerName: "Runs on",
      valueFormatter: ({ value }) => STAGE_LABELS[value] || value,
      ...fixed(112),
    },
    {
      field: "action",
      headerName: "Action",
      // A setting, not a status: plain text, as the design system's table
      // keeps its one filled badge for status.
      valueFormatter: ({ value }) => actionName(value),
      ...fixed(101),
    },
    {
      field: "threshold",
      headerName: "Threshold",
      headerTooltip: "A match scoring below this is ignored",
      valueFormatter: ({ value }) => thresholdText(value),
      ...fixed(125),
      type: "rightAligned",
    },
    {
      field: "triggers",
      headerName: "Matches",
      headerTooltip: "Requests this rule matched in the last 7 days",
      valueFormatter: ({ value, data }) =>
        data?.statsState === "error"
          ? "Not available"
          : data?.statsState === "loading"
            ? "Loading…"
            : value === null || value === undefined
              ? EMPTY
              : value,
      ...fixed(115),
      type: "rightAligned",
    },
    {
      field: "blocked",
      headerName: "Blocked",
      headerTooltip: "Requests this rule blocked in the last 7 days",
      valueFormatter: ({ value, data }) =>
        data?.statsState === "error"
          ? "Not available"
          : data?.statsState === "loading"
            ? "Loading…"
            : value === null || value === undefined
              ? EMPTY
              : value,
      ...fixed(111),
      type: "rightAligned",
    },
    {
      field: "accuracy",
      headerName: "Accuracy",
      headerTooltip: "Reviews marked correct in Feedback, out of all reviews",
      valueFormatter: ({ value, data }) =>
        data?.feedbackState === "error"
          ? "Not available"
          : data?.feedbackState === "loading"
            ? "Loading…"
            : value === null || value === undefined
              ? EMPTY
              : `${Math.round(value)}%`,
      ...fixed(122),
      type: "rightAligned",
    },
    {
      colId: "status",
      field: "enabled",
      headerName: enforced ? "On" : "Status",
      cellRenderer: StatusCell,
      sortable: false,
      // Room for the switch or Set up, and Not enforced (120 px) while the
      // pipeline is off; pinned so the switch stays on screen when the
      // middle columns scroll.
      ...fixed(enforced ? 80 : 128),
      pinned: "right",
    },
  ];
}
