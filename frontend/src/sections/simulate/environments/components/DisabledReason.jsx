import PropTypes from "prop-types";
import { Box } from "@mui/material";
import CustomTooltip from "src/components/tooltip";

export default function DisabledReason({ disabled, reason, children }) {
  return (
    <CustomTooltip
      show={Boolean(disabled && reason)}
      arrow
      size="small"
      title={reason ?? ""}
    >
      <Box component="span" sx={{ display: "inline-flex", flexShrink: 0 }}>
        {children}
      </Box>
    </CustomTooltip>
  );
}
DisabledReason.propTypes = {
  disabled: PropTypes.bool,
  reason: PropTypes.node,
  children: PropTypes.node.isRequired,
};
