import React from "react";
import PropTypes from "prop-types";
import { Link, Stack, Typography } from "@mui/material";
import { Link as RouterLink, useInRouterContext } from "react-router-dom";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";

// Under a provider's name, when a key for it is connected in AI Gateway. That
// key is managed there: the card's own add, edit and delete act only on the
// key saved here, which runs use first when both exist.
const GatewayConnectedNotice = ({ provider }) => {
  const inRouter = useInRouterContext();
  if (!provider?.gatewayConnected) return null;
  const href = paths.dashboard.gateway.providers;
  return (
    <Stack
      direction="row"
      alignItems="center"
      flexWrap="wrap"
      gap={0.75}
      data-testid="gateway-connected-notice"
      sx={{ minWidth: 0 }}
    >
      <Iconify
        icon="solar:check-circle-linear"
        width={14}
        aria-hidden
        sx={{ flexShrink: 0, color: "status.success.fg" }}
      />
      <Typography typography="s1" color="text.primary">
        {provider.hasKey
          ? "Also connected via AI Gateway"
          : "Connected via AI Gateway"}
      </Typography>
      <Link
        {...(inRouter ? { component: RouterLink, to: href } : { href })}
        typography="s1"
        aria-label={`Manage ${provider.display_name || provider.provider} in AI Gateway`}
      >
        Manage
      </Link>
    </Stack>
  );
};

GatewayConnectedNotice.propTypes = {
  provider: PropTypes.shape({
    provider: PropTypes.string,
    display_name: PropTypes.string,
    hasKey: PropTypes.bool,
    gatewayConnected: PropTypes.bool,
  }),
};

export default GatewayConnectedNotice;
