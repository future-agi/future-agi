import PropTypes from "prop-types";
import { Stack, Typography } from "@mui/material";
import { TRIAL_COMPARE_COPY as C } from "../callTraces.constants";
import { linkSx } from "./sequenceLayout";

/* The two trials couldn't be read side by side: say so, and read them again on Try again. */
export default function CompareError({ onRetry }) {
  return (
    <Stack
      direction="row"
      spacing={1}
      alignItems="center"
      sx={{ px: 1.5, py: 1.5 }}
    >
      <Typography sx={{ typography: "s3", color: "error.main" }}>
        {C.unreadable}
      </Typography>
      <Typography
        component="button"
        type="button"
        onClick={onRetry}
        sx={linkSx}
      >
        {C.retry}
      </Typography>
    </Stack>
  );
}

CompareError.propTypes = {
  onRetry: PropTypes.func.isRequired,
};
