import { Box, IconButton, Tooltip } from "@mui/material";
import React from "react";
import PropTypes from "prop-types";
import { enqueueSnackbar } from "notistack";
import { copyToClipboard } from "src/utils/utils";
import SvgColor from "src/components/svg-color";
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";

const maskString = (str) => {
  const value = String(str || "");
  if (!value) return "-";
  const start = value.slice(0, 4);
  const end = value.slice(-4);
  return start + "**********" + end;
};

// focusable: whether a masked value is a tab stop for its tooltip. A row shows two
// masked keys with the same tooltip, so only one of them needs to take focus.
const SecretKeyRenderer = ({ value, focusable = true }) => {
  const rawValue = String(value || "");
  const isMasked = rawValue.includes("*");

  return (
    <Box
      sx={{
        display: "flex",
        alignItems: "center",
        height: "100%",
        gap: "12px",
      }}
    >
      {isMasked ? (
        <Tooltip
          describeChild
          title="Keys can only be copied when created. Create a new key if you lost this one."
        >
          <span tabIndex={focusable ? 0 : undefined}>{rawValue}</span>
        </Tooltip>
      ) : (
        maskString(value)
      )}
      {!isMasked && rawValue && (
        <IconButton
          onClick={async () => {
            if (await copyToClipboard(value)) {
              trackEvent(Events.apikeyCopied, {
                [PropertyName.click]: "copied",
              });
              enqueueSnackbar("Copied to clipboard", {
                variant: "success",
              });
              return;
            }
            enqueueSnackbar(
              "Could not copy automatically. Please copy the key manually.",
              { variant: "error" },
            );
          }}
          size="small"
        >
          <SvgColor
            src="/assets/icons/ic_copy.svg"
            sx={{ width: "14px", height: "14px", color: "text.primary" }}
          />
        </IconButton>
      )}
    </Box>
  );
};

SecretKeyRenderer.propTypes = {
  value: PropTypes.string,
  focusable: PropTypes.bool,
};

export default SecretKeyRenderer;
