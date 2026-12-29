import { Box, Tooltip } from "@mui/material";

const DEFAULT_REQUIRED_TIP =
  "A failing score fails the conversation, even when its sub-goals pass.";

interface EvalRequirementBadgeProps {
  required: boolean;
  tip?: string;
}

/** Shared Required vs Optional indicator for evaluation verdicts in call drawers. */
export default function EvalRequirementBadge({
  required,
  tip = DEFAULT_REQUIRED_TIP,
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
          Required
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
      Optional
    </Box>
  );
}
