import PropTypes from "prop-types";
import { Box } from "@mui/material";
import { verificationModeLabelOf, worldRuntimeLabelOf } from "./benchmarkCopy";

/**
 * Renders the parity verification mode label (e.g. "Live upstream world replay")
 * and, when present, a human-readable world runtime suffix with the raw runtime
 * identifier exposed via title tooltip.
 */
export default function VerificationModeValue({
  verificationMode,
  worldRuntime = null,
}) {
  const label = verificationModeLabelOf(verificationMode);
  if (!label) return null;

  const runtimeLabel = worldRuntime
    ? worldRuntimeLabelOf(worldRuntime) || worldRuntime
    : null;

  return (
    <>
      <span>{label}</span>
      {runtimeLabel && (
        <Box
          component="span"
          title={worldRuntime}
          sx={{ typography: "s3", color: "text.tertiary" }}
        >
          {` · ${runtimeLabel}`}
        </Box>
      )}
    </>
  );
}

VerificationModeValue.propTypes = {
  verificationMode: PropTypes.string,
  worldRuntime: PropTypes.string,
};
