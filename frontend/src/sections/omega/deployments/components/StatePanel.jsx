import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";

import { dsRadius } from "src/theme/ds-tokens";

import DeployIcon, { DEPLOY_ICON_NAMES } from "./DeployIcon";

// Design System calm centered state (empty, unavailable, refused, not found):
// muted neutral icon tile, crisp title, tertiary body and at most one primary
// action. Never renders sample data.
export default function StatePanel({
  icon = "rocket",
  title,
  description,
  hint,
  action,
  compact = false,
  testId,
}) {
  return (
    <Box
      role="status"
      data-testid={testId}
      sx={{
        flex: 1,
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        px: 2,
        py: compact ? 4 : { xs: 6, sm: 8 },
      }}
    >
      <Box
        sx={{
          maxWidth: 420,
          width: "100%",
          textAlign: "center",
          display: "flex",
          flexDirection: "column",
          alignItems: "center",
          gap: 1.5,
        }}
      >
        <Box
          sx={{
            width: compact ? 32 : 40,
            height: compact ? 32 : 40,
            borderRadius: `${dsRadius.md}px`,
            display: "grid",
            placeItems: "center",
            color: "text.secondary",
            bgcolor: "background.muted",
          }}
        >
          <DeployIcon name={icon} size={compact ? 16 : 20} />
        </Box>
        <Box>
          <Typography
            component="h2"
            typography="s1"
            fontWeight="fontWeightSemiBold"
            color="text.primary"
          >
            {title}
          </Typography>
          {description && (
            <Typography
              typography="s1"
              color="text.tertiary"
              component="p"
              sx={{ mt: 0.5, overflowWrap: "anywhere" }}
            >
              {description}
            </Typography>
          )}
          {hint && (
            <Typography
              typography="s2"
              color="text.secondary"
              component="p"
              sx={{ mt: 1, overflowWrap: "anywhere" }}
            >
              {hint}
            </Typography>
          )}
        </Box>
        {action}
      </Box>
    </Box>
  );
}

StatePanel.propTypes = {
  icon: PropTypes.oneOf(DEPLOY_ICON_NAMES),
  title: PropTypes.node.isRequired,
  description: PropTypes.node,
  hint: PropTypes.node,
  action: PropTypes.node,
  compact: PropTypes.bool,
  testId: PropTypes.string,
};
