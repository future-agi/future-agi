import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import IconButton from "@mui/material/IconButton";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";

import SvgColor from "src/components/svg-color";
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
              <SvgColor src="/assets/icons/ic_check.svg" aria-hidden="true" />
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

export function RuleIdentityCell({ data, value }) {
  const id = data?.rule;
  return (
    // The rule as the row title (12/500, default text colour), its copy
    // control beside it.
    <Box
      sx={{ display: "flex", alignItems: "center", gap: 0.5, height: "100%" }}
    >
      <Typography
        component="div"
        variant="s1"
        fontWeight="fontWeightMedium"
        color="text.primary"
        noWrap
        sx={{ flex: 1, minWidth: 0 }}
      >
        {value}
      </Typography>
      {id && <CopyRuleId id={id} />}
    </Box>
  );
}

RuleIdentityCell.propTypes = {
  data: PropTypes.shape({ rule: PropTypes.string }),
  value: PropTypes.string,
};
