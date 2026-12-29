import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";

import CustomTooltip from "src/components/tooltip";
import {
  SUB_GOAL_TOOLTIP_COPY,
  formatSubGoalEvidence,
  formatSubGoalVerdictLabel,
  subGoalTooltipBodyText,
} from "./subGoalTooltip.constants";
import {
  SUB_GOAL_VERDICT,
  resolveSubGoalVerdict,
} from "src/api/simulate-environments/subGoals";

export function SubGoalTooltipContent({
  name,
  verdict,
  unscoredResult = null,
  reason = "",
  evidence = null,
  citedTurn = null,
  subtitle = null,
  passCounts = null,
  verdictLabel = null,
}) {
  const resolvedVerdict = resolveSubGoalVerdict({
    verdict,
  });
  const isPending = resolvedVerdict === SUB_GOAL_VERDICT.PENDING;
  // A label the row gives (a flaky sub-goal over several trials) wins.
  const verdictText =
    verdictLabel?.text ||
    formatSubGoalVerdictLabel(resolvedVerdict, unscoredResult, passCounts);
  const verdictColor =
    verdictLabel?.color ||
    SUB_GOAL_TOOLTIP_COPY.verdictColor[resolvedVerdict] ||
    "text.secondary";
  const trimmedReason = typeof reason === "string" ? reason.trim() : "";
  const bodyText = subGoalTooltipBodyText({
    verdict: resolvedVerdict,
    reason,
  });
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
        bodyText && (
          <Typography
            sx={{
              typography: "s3",
              color: trimmedReason ? "text.secondary" : "text.tertiary",
              whiteSpace: "pre-wrap",
              wordBreak: "break-word",
            }}
          >
            {bodyText}
          </Typography>
        )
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
  passCounts: PropTypes.shape({
    passed: PropTypes.number,
    total: PropTypes.number,
  }),
  verdictLabel: PropTypes.shape({
    text: PropTypes.string,
    color: PropTypes.string,
  }),
};

export default function SubGoalTooltip({
  name,
  verdict,
  unscoredResult = null,
  reason = "",
  evidence = null,
  citedTurn = null,
  subtitle = null,
  passCounts = null,
  verdictLabel = null,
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
          passCounts={passCounts}
          verdictLabel={verdictLabel}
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
  passCounts: PropTypes.shape({
    passed: PropTypes.number,
    total: PropTypes.number,
  }),
  verdictLabel: PropTypes.shape({
    text: PropTypes.string,
    color: PropTypes.string,
  }),
  children: PropTypes.node.isRequired,
};
