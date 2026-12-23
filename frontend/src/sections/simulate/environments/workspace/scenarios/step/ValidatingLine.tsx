import { Collapse, Stack, Typography, useMediaQuery } from "@mui/material";
import Iconify from "src/components/iconify";
import { LIFECYCLE_COPY } from "../scenarios.constants";
import type { RunningValidation } from "./scenariosStep.types";

interface ValidatingLineProps {
  runningValidation?: RunningValidation;
}

// The tab's one line while a validation runs.
export default function ValidatingLine({
  runningValidation,
}: ValidatingLineProps) {
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  return (
    <Collapse
      in={Boolean(runningValidation?.job_id)}
      timeout={reduceMotion ? 0 : undefined}
      unmountOnExit
      sx={{ flexShrink: 0 }}
    >
      <Stack
        role="status"
        direction="row"
        alignItems="center"
        spacing={1}
        data-testid="validating-line"
        sx={{ pb: 1 }}
      >
        <Iconify
          icon="solar:hourglass-line-linear"
          width={14}
          sx={{ color: "text.secondary", flexShrink: 0 }}
        />
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          {LIFECYCLE_COPY.validate.runningLine(
            runningValidation?.scenario_keys?.length ||
              runningValidation?.to_prove,
          )}
        </Typography>
      </Stack>
    </Collapse>
  );
}
