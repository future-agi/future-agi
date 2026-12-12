import PropTypes from "prop-types";
import { Box, Tooltip } from "@mui/material";
import {
  verificationModeDescriptionOf,
  verificationModeLabelOf,
  worldRuntimeDescriptionOf,
  worldRuntimeLabelOf,
} from "./benchmarkCopy";

/**
 * Renders the parity verification mode label (e.g. "Live upstream world replay"
 * or "Bundled reference suite") and, when present, a human-readable world
 * runtime suffix with accessible MUI Tooltips explaining both values.
 */
export default function VerificationModeValue({
  verificationMode,
  worldRuntime = null,
}) {
  const label = verificationModeLabelOf(verificationMode);
  if (!label) return null;

  const modeDescription = verificationModeDescriptionOf(verificationMode);
  const runtimeLabel = worldRuntime
    ? worldRuntimeLabelOf(worldRuntime) || worldRuntime
    : null;
  const runtimeDescription = worldRuntime
    ? worldRuntimeDescriptionOf(worldRuntime) ||
      `Runtime identifier: ${worldRuntime}`
    : null;

  return (
    <>
      {modeDescription ? (
        <Tooltip title={modeDescription} describeChild placement="top">
          <Box
            component="span"
            tabIndex={0}
            sx={{
              textDecoration: "underline dotted",
              textUnderlineOffset: "2px",
            }}
          >
            {label}
          </Box>
        </Tooltip>
      ) : (
        <span>{label}</span>
      )}
      {runtimeLabel && (
        <Tooltip title={runtimeDescription} describeChild placement="top">
          <Box
            component="span"
            tabIndex={0}
            data-world-runtime={worldRuntime}
            sx={{
              typography: "s3",
              color: "text.tertiary",
              textDecoration: "underline dotted",
              textUnderlineOffset: "2px",
            }}
          >
            {` · ${runtimeLabel}`}
          </Box>
        </Tooltip>
      )}
    </>
  );
}

VerificationModeValue.propTypes = {
  verificationMode: PropTypes.string,
  worldRuntime: PropTypes.string,
};
