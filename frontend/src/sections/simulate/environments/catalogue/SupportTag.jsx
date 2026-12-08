import PropTypes from "prop-types";
import { Box } from "@mui/material";
import { T12 } from "../buildDrawer/drawerStyles";

const TONE_BY_STATUS = {
  ready_to_run: {
    color: "status.success.fg",
    bgcolor: "status.success.bg",
    borderColor: "status.success.border",
  },
  checks_pending: {
    color: "status.warning.fg",
    bgcolor: "status.warning.bg",
    borderColor: "status.warning.border",
  },
  discovered_unsupported: {
    color: "status.neutral.fg",
    bgcolor: "status.neutral.bg",
    borderColor: "status.neutral.border",
  },
};

/**
 * Quiet single support tag rendered on a catalogue card or detail header.
 * Each card displays at most one of these.
 */
export default function SupportTag({ status, label }) {
  const tone = TONE_BY_STATUS[status] || TONE_BY_STATUS.discovered_unsupported;
  return (
    <Box
      component="span"
      data-support-status={status}
      sx={{
        ...T12,
        fontWeight: 500,
        px: 0.75,
        height: 20,
        display: "inline-flex",
        alignItems: "center",
        border: "1px solid",
        borderRadius: "4px",
        flexShrink: 0,
        whiteSpace: "nowrap",
        ...tone,
      }}
    >
      {label}
    </Box>
  );
}

SupportTag.propTypes = {
  status: PropTypes.string,
  label: PropTypes.string.isRequired,
};
