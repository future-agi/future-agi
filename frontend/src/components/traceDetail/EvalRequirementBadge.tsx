import { Box, Tooltip } from "@mui/material";
import { EVALS_COPY } from "src/sections/simulate/environments/workspace/evals/evals.constants";

interface EvalRequirementBadgeProps {
  required: boolean;
  tip?: string;
}

export default function EvalRequirementBadge({
  required,
  tip = EVALS_COPY.requiredTip,
}: EvalRequirementBadgeProps) {
  if (required) {
    return (
      <Tooltip arrow title={tip}>
        <Box
          component="span"
          data-testid="required-eval-marker"
          sx={{
            display: "inline-flex",
            alignItems: "center",
            flexShrink: 0,
            height: 18,
            px: 0.625,
            borderRadius: "4px",
            border: "1px solid",
            borderColor: "text.disabled",
            typography: "s3",
            fontWeight: 600,
            color: "text.primary",
          }}
        >
          {EVALS_COPY.required}
        </Box>
      </Tooltip>
    );
  }
  return (
    <Box
      component="span"
      data-testid="optional-eval-marker"
      sx={{
        display: "inline-flex",
        alignItems: "center",
        flexShrink: 0,
        typography: "s3",
        color: "text.tertiary",
      }}
    >
      {EVALS_COPY.optional}
    </Box>
  );
}
