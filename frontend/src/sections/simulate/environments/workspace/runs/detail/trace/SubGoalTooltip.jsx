import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";

import CustomTooltip from "src/components/tooltip";
import {
  SUB_GOAL_TOOLTIP_COPY,
  SUB_GOAL_VERDICT,
  formatSubGoalEvidence,
  formatSubGoalVerdictLabel,
  resolveSubGoalVerdict,
} from "./subGoalTooltip.constants";

export function SubGoalTooltipContent({
  name,
  verdict,
  unscoredResult = null,
  reason = "",
  evidence = null,
  citedTurn = null,
  subtitle = null,
}) {
  const resolvedVerdict = resolveSubGoalVerdict({
    verdict,
    result: unscoredResult,
  });
  const isPending = resolvedVerdict === SUB_GOAL_VERDICT.PENDING;
  const verdictText = formatSubGoalVerdictLabel(
    resolvedVerdict,
    unscoredResult,
  );
  const verdictColor =
    SUB_GOAL_TOOLTIP_COPY.verdictColor[resolvedVerdict] || "text.secondary";
  const trimmedReason = typeof reason === "string" ? reason.trim() : "";
  const evidenceText = formatSubGoalEvidence({ evidence, citedTurn });

  return (
    <Stack spacing={0.5} sx={{ minWidth: 160 }}>
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        spacing={1.5}
      >
        <Typography
          sx={{
            typography: "s2",
            fontWeight: 600,
            color: "text.primary",
            wordBreak: "break-word",
          }}
        >
          {name || "Sub-goal"}
        </Typography>
        {!isPending && (
          <Typography
            component="span"
            sx={{
              typography: "s3",
              fontWeight: 500,
              color: verdictColor,
              flexShrink: 0,
            }}
          >
            {verdictText}
          </Typography>
        )}
      </Stack>
      {subtitle && (
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {subtitle}
        </Typography>
      )}
      {isPending ? (
        <Typography sx={{ typography: "s3", color: verdictColor }}>
          {SUB_GOAL_TOOLTIP_COPY.grading}
        </Typography>
      ) : (
        <Typography
          sx={{
            typography: "s3",
            color: trimmedReason ? "text.secondary" : "text.tertiary",
            whiteSpace: "pre-wrap",
            wordBreak: "break-word",
          }}
        >
          {trimmedReason || SUB_GOAL_TOOLTIP_COPY.noReason}
        </Typography>
      )}
      {!isPending && evidenceText && (
        <Box sx={{ pt: 0.25 }}>
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            {evidenceText}
          </Typography>
        </Box>
      )}
    </Stack>
  );
}

SubGoalTooltipContent.propTypes = {
  name: PropTypes.string,
  verdict: PropTypes.oneOf(Object.values(SUB_GOAL_VERDICT)),
  unscoredResult: PropTypes.string,
  reason: PropTypes.string,
  evidence: PropTypes.arrayOf(PropTypes.string),
  citedTurn: PropTypes.number,
  subtitle: PropTypes.string,
};

export default function SubGoalTooltip({
  name,
  verdict,
  unscoredResult = null,
  reason = "",
  evidence = null,
  citedTurn = null,
  subtitle = null,
  children,
}) {
  return (
    <CustomTooltip
      show
      card
      arrow
      title={
        <SubGoalTooltipContent
          name={name}
          verdict={verdict}
          unscoredResult={unscoredResult}
          reason={reason}
          evidence={evidence}
          citedTurn={citedTurn}
          subtitle={subtitle}
        />
      }
    >
      {children}
    </CustomTooltip>
  );
}

SubGoalTooltip.propTypes = {
  name: PropTypes.string,
  verdict: PropTypes.oneOf(Object.values(SUB_GOAL_VERDICT)),
  unscoredResult: PropTypes.string,
  reason: PropTypes.string,
  evidence: PropTypes.arrayOf(PropTypes.string),
  citedTurn: PropTypes.number,
  subtitle: PropTypes.string,
  children: PropTypes.node.isRequired,
};
