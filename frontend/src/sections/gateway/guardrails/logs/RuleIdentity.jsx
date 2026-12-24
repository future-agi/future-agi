import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import IconButton from "@mui/material/IconButton";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";

import Iconify from "src/components/iconify";
import { GatewayIcon } from "../../shell/gateway-icons";
import CopyReferenceWithFallback from "../../components/CopyReferenceWithFallback";

export function CopyRuleId({ id, touch = false }) {
  return (
    <CopyReferenceWithFallback
      key={id}
      value={id}
      feedbackDuration={2000}
      floating={!touch}
      fallbackSx={touch ? { width: "min(42vw, 176px)" } : undefined}
      renderTrigger={({ copy, copied, failed }) => (
        <Tooltip title={failed ? "" : copied ? "Copied" : "Copy rule ID"}>
          <IconButton
            size="small"
            data-copy-rule-id=""
            aria-label={copied ? "Copied" : "Copy rule ID"}
            sx={touch ? { minWidth: 44, minHeight: 44 } : undefined}
            onClick={copy}
          >
            {copied ? (
              <Iconify
                icon="solar:check-linear"
                width={16}
                aria-hidden="true"
                data-copied-check=""
              />
            ) : (
              <GatewayIcon name="copy" size={16} aria-hidden="true" />
            )}
          </IconButton>
        </Tooltip>
      )}
    />
  );
}

CopyRuleId.propTypes = {
  id: PropTypes.string.isRequired,
  touch: PropTypes.bool,
};

// The rule's name; its id is copied from the request drawer, not each row.
export function RuleIdentityCell({ value }) {
  return (
    <Box
      sx={{ display: "flex", alignItems: "center", gap: 0.5, height: "100%" }}
    >
      <Typography
        component="div"
        variant="s1"
        noWrap
        sx={{ flex: 1, minWidth: 0 }}
      >
        {value}
      </Typography>
    </Box>
  );
}

RuleIdentityCell.propTypes = {
  value: PropTypes.string,
};
