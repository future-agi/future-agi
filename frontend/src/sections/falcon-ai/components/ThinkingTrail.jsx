import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import ButtonBase from "@mui/material/ButtonBase";
import Collapse from "@mui/material/Collapse";
import Typography from "@mui/material/Typography";
import Iconify from "src/components/iconify";
import {
  classifySteps,
  formatElapsed,
  humanize,
  RETRIED,
  trailSummary,
} from "../helpers/toolTrail";
import ToolCallCard from "./ToolCallCard";

export default function ThinkingTrail({ toolCalls, isStreaming = false }) {
  const [expanded, setExpanded] = useState(false);
  const startedAt = useRef(null);
  const [elapsed, setElapsed] = useState(null);

  const steps = classifySteps(toolCalls);
  const { total, failed, retried, waiting, cancelled, asked, current } =
    trailSummary(steps);
  const live = isStreaming && Boolean(current);

  useEffect(() => {
    if (live && startedAt.current === null) {
      startedAt.current = Date.now();
    }
    if (!live && startedAt.current !== null && elapsed === null) {
      setElapsed(Date.now() - startedAt.current);
    }
  }, [live, elapsed]);

  if (total === 0) return null;

  const stepLabel = total === 1 ? "1 step" : `${total} steps`;
  const parts = [stepLabel];
  if (elapsed !== null && !live) parts.push(formatElapsed(elapsed));
  if (retried > 0) parts.push(`${retried} retried`);
  if (waiting > 0) parts.push(`${waiting} waiting for you`);
  if (cancelled > 0) parts.push(`${cancelled} cancelled`);
  if (asked > 0) parts.push(`${asked} needed your OK`);
  if (failed > 0) parts.push(`${failed} failed`);

  const summaryText = live
    ? `${humanize(current.tool_name)}…`
    : parts.join(" · ");

  const icon = live
    ? "solar:refresh-linear"
    : failed > 0
      ? "solar:danger-triangle-linear"
      : waiting > 0
        ? "solar:clock-circle-linear"
        : "solar:check-circle-linear";
  const iconColor = live
    ? "text.secondary"
    : failed > 0
      ? "error.main"
      : waiting + cancelled + asked > 0
        ? "text.secondary"
        : "success.main";

  return (
    <Box sx={{ my: 0.75 }}>
      <ButtonBase
        type="button"
        onClick={() => setExpanded((prev) => !prev)}
        aria-expanded={expanded}
        sx={{
          display: "inline-flex",
          alignItems: "center",
          gap: 0.75,
          px: 1,
          py: 0.5,
          borderRadius: 1,
          border: "1px solid",
          borderColor: "divider",
          bgcolor: "background.neutral",
          color: "text.secondary",
          "&:hover": { color: "text.primary", bgcolor: "action.hover" },
        }}
      >
        <Iconify icon={icon} width={14} sx={{ color: iconColor }} />
        <Typography variant="s2" component="span" color="inherit">
          {summaryText}
        </Typography>
        <Iconify
          icon={
            expanded
              ? "solar:alt-arrow-up-linear"
              : "solar:alt-arrow-down-linear"
          }
          width={14}
          sx={{ color: "text.disabled" }}
        />
      </ButtonBase>

      <Collapse in={expanded} unmountOnExit>
        <Box
          sx={{
            mt: 0.75,
            pl: 1.5,
            borderLeft: "2px solid",
            borderColor: "divider",
            display: "flex",
            flexDirection: "column",
            gap: 0.75,
          }}
        >
          {steps.map((step, idx) => (
            <ToolCallCard
              key={step.call_id || `${step.tool_name}-${idx}`}
              toolCall={{
                ...step,
                status: step.outcome === RETRIED ? RETRIED : step.status,
              }}
            />
          ))}
        </Box>
      </Collapse>
    </Box>
  );
}

ThinkingTrail.propTypes = {
  toolCalls: PropTypes.arrayOf(PropTypes.object).isRequired,
  isStreaming: PropTypes.bool,
};
