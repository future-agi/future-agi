import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";

import EmptyState from "src/components/empty-state";

import { GATEWAY_ICON_NAMES, GatewayIcon } from "../shell/gateway-icons";

// The one empty state of the AI Gateway, following the Design System
// EmptyState layout with at most one action. The presets keep the wording
// the gateway pages already use.
const VARIANTS = {
  "no-gateway": {
    icon: "gateway",
    title: "Gateway page unavailable",
    description:
      "We couldn't load the gateway page. Try again in a moment. If this continues, contact your administrator.",
    ctaLabel: "Try again",
  },
  "no-data": {
    icon: "inbox",
    title: "No data yet",
    description:
      "Data will appear here once requests start flowing through the gateway.",
  },
  "no-results": {
    icon: "search",
    title: "No results found",
    description: "Try adjusting your filters or search query.",
    ctaLabel: "Clear filters",
  },
};

const GatewayEmptyState = ({
  variant = "no-data",
  icon,
  onAction,
  actionLabel,
  actionDisabled = false,
  title,
  description,
  titleComponent = "div",
  errorMessage,
  sx,
}) => {
  const preset = VARIANTS[variant] || VARIANTS["no-data"];
  const buttonLabel = actionLabel || preset.ctaLabel;
  const iconNode = <GatewayIcon name={icon || preset.icon} size={20} />;
  const resolvedTitle = title || preset.title;
  const resolvedDescription = (
    <>
      {description || preset.description}
      {typeof errorMessage === "string" && errorMessage.trim() && (
        <Typography
          component="span"
          typography="s2"
          color="status.danger.fg"
          sx={{ display: "block", mt: 1 }}
        >
          {errorMessage}
        </Typography>
      )}
    </>
  );
  const actionButton =
    onAction && buttonLabel ? (
      <Button
        variant={variant === "no-results" ? "outlined" : "contained"}
        color="primary"
        onClick={onAction}
        disabled={actionDisabled}
      >
        {buttonLabel}
      </Button>
    ) : null;

  if (titleComponent === "h2") {
    return (
      <EmptyState
        icon={iconNode}
        title={resolvedTitle}
        description={resolvedDescription}
        action={actionButton}
        sx={{ py: { xs: 6, sm: 8 }, px: 2, height: "auto", flex: 1, ...sx }}
      />
    );
  }

  return (
    <Stack
      alignItems="center"
      justifyContent="flex-start"
      spacing={3}
      sx={{
        flexGrow: 1,
        flex: 1,
        width: 1,
        py: { xs: 6, sm: 8 },
        px: 2,
        height: "auto",
        textAlign: "center",
        ...sx,
      }}
    >
      <Stack alignItems="center" spacing={1.5} sx={{ maxWidth: 400 }}>
        <Box
          sx={{
            width: 40,
            height: 40,
            borderRadius: 1,
            display: "grid",
            placeItems: "center",
            bgcolor: "background.muted",
            color: "text.secondary",
          }}
        >
          {iconNode}
        </Box>
        <Stack spacing={0.5} alignItems="center">
          <Typography
            component={titleComponent}
            sx={{
              fontSize: 13,
              lineHeight: "20px",
              fontWeight: 600,
              color: "text.primary",
            }}
          >
            {resolvedTitle}
          </Typography>
          <Typography
            sx={{ fontSize: 12, lineHeight: "18px", color: "text.tertiary" }}
          >
            {resolvedDescription}
          </Typography>
        </Stack>
        {actionButton && (
          <Stack
            direction="row"
            spacing={1.5}
            alignItems="center"
            sx={{ pt: 0.5 }}
          >
            {actionButton}
          </Stack>
        )}
      </Stack>
    </Stack>
  );
};

GatewayEmptyState.propTypes = {
  variant: PropTypes.oneOf(["no-gateway", "no-data", "no-results"]),
  icon: PropTypes.oneOf(GATEWAY_ICON_NAMES),
  onAction: PropTypes.func,
  actionLabel: PropTypes.string,
  actionDisabled: PropTypes.bool,
  title: PropTypes.string,
  description: PropTypes.node,
  // Optional heading element for the title, forwarded to EmptyLayout.
  titleComponent: PropTypes.elementType,
  errorMessage: PropTypes.string,
  sx: PropTypes.object,
};

export default GatewayEmptyState;
