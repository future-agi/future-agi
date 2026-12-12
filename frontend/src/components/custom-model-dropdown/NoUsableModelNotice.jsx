import React from "react";
import PropTypes from "prop-types";
import { Box, Button, Link, Typography } from "@mui/material";
import { Link as RouterLink, useInRouterContext } from "react-router-dom";
import {
  MODEL_DROPDOWN_MESSAGES,
  NO_USABLE_MODEL_ADD_KEY_COPY,
  NO_USABLE_MODEL_COPY as COPY,
} from "./constants";
import {
  AI_PROVIDERS_HREF,
  CREDITS_ROUTE,
  creditsCopy,
  creditsLinkHref,
} from "./noUsableModel";

// One line that says what works when no model in a menu can run here: the
// user's own provider key, and, when the organization's Future AGI credits
// are on, the gateway path this deployment serves (Try it, or an API key).
const NoUsableModelNotice = ({
  creditsRoute = CREDITS_ROUTE.NONE,
  model,
  onLinkClick,
  onAddKey,
  hideAddKeyButton = false,
  sx,
  ...rest
}) => {
  const inRouter = useInRouterContext();
  const linkProps = (href) => ({
    ...(inRouter ? { component: RouterLink, to: href } : { href }),
    underline: "hover",
    onClick: onLinkClick,
  });
  const credits = creditsCopy(creditsRoute);
  const creditsHref = credits ? creditsLinkHref(creditsRoute, model) : null;
  const creditsPart =
    credits && creditsHref ? (
      <>
        {credits.start}
        <Link {...linkProps(creditsHref)}>{credits.link}</Link>
        {credits.end}
      </>
    ) : (
      COPY.END
    );
  const textSx = {
    fontSize: "12px",
    lineHeight: "16px",
    color: "text.secondary",
  };
  // Where the key form opens from the menu, say so plainly and offer it.
  if (onAddKey) {
    return (
      <Box
        sx={{ display: "flex", alignItems: "center", gap: 1, ...sx }}
        {...rest}
      >
        <Typography
          component="p"
          data-testid="no-usable-model-notice"
          sx={textSx}
        >
          {NO_USABLE_MODEL_ADD_KEY_COPY.START}
          {creditsPart}
        </Typography>
        {hideAddKeyButton ? null : (
          <Button
            size="small"
            variant="outlined"
            onClick={onAddKey}
            sx={{ flexShrink: 0 }}
          >
            {MODEL_DROPDOWN_MESSAGES.ADD_KEY}
          </Button>
        )}
      </Box>
    );
  }
  return (
    <Typography
      component="p"
      data-testid="no-usable-model-notice"
      sx={{ ...textSx, ...sx }}
      {...rest}
    >
      {COPY.START}
      <Link {...linkProps(AI_PROVIDERS_HREF)}>{COPY.PROVIDERS_LINK}</Link>
      {COPY.PROVIDERS_END}
      {creditsPart}
    </Typography>
  );
};

NoUsableModelNotice.propTypes = {
  creditsRoute: PropTypes.oneOf(Object.values(CREDITS_ROUTE)),
  // The one model the line is about, for its Try it link.
  model: PropTypes.shape({
    provider: PropTypes.string,
    model: PropTypes.string,
  }),
  onLinkClick: PropTypes.func,
  // Opens the provider key form; when set the line offers an Add key button.
  onAddKey: PropTypes.func,
  // The menu already has an Add key per provider group: say it, offer it once.
  hideAddKeyButton: PropTypes.bool,
  sx: PropTypes.object,
};

export default NoUsableModelNotice;
