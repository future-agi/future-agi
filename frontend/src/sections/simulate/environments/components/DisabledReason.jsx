import PropTypes from "prop-types";
import { Box } from "@mui/material";
import CustomTooltip from "src/components/tooltip";

export default function DisabledReason({ disabled, reason, children }) {
  const blocked = Boolean(disabled && reason);
  return (
    <CustomTooltip show arrow size="small" title={blocked ? reason : ""}>
      <Box
        component="span"
        tabIndex={blocked ? 0 : undefined}
        sx={{ display: "inline-flex", flexShrink: 0 }}
      >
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
