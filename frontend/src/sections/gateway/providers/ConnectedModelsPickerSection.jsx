import React, { useMemo } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import ButtonBase from "@mui/material/ButtonBase";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";

import { useInRouterContext } from "react-router-dom";
import { RouterLink } from "src/routes/components";

import ConnectedAccountBadge from "./ConnectedAccountBadge";
import useConnectedAccountModels, {
  CONNECTED_ACCOUNTS_MANAGE_PATH,
} from "./hooks/useConnectedAccountModels";

const MAX_ROWS = 12;

/**
 * "Connected Accounts" group for a model picker. Each row opens the shared
 * Test dialog (onTest) — a real request through the user's connected
 * accounts — rather than picking the model for this screen's runs, which use
 * the keys in Settings > AI Providers. Renders nothing until the user has
 * connected-account models, so pickers look unchanged without them.
 */
export default function ConnectedModelsPickerSection({
  enabled = true,
  search = "",
  onTest,
  onManage,
  sx,
}) {
  const { connectedModels } = useConnectedAccountModels({ enabled });
  const linkComponent = useInRouterContext() ? RouterLink : "a";
  const query = String(search || "")
    .trim()
    .toLowerCase();
  const shown = useMemo(
    () =>
      query
        ? connectedModels.filter(
            (m) =>
              m.displayName.toLowerCase().includes(query) ||
              m.providerLabel.toLowerCase().includes(query),
          )
        : connectedModels,
    [connectedModels, query],
  );

  if (!enabled || shown.length === 0) return null;

  return (
    <Box
      role="group"
      aria-label="Connected Accounts"
      data-testid="connected-models-picker-section"
      sx={{ pb: 0.5, borderBottom: "1px solid", borderColor: "divider", ...sx }}
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={0.75}
        sx={{ px: "6px", pt: 1, pb: 0.5 }}
      >
        <Typography
          variant="s2"
          color="text.secondary"
          fontWeight="fontWeightMedium"
        >
          Connected Accounts
        </Typography>
        <ConnectedAccountBadge />
        <Box sx={{ flex: 1 }} />
        <Button
          size="small"
          variant="text"
          component={linkComponent}
          href={CONNECTED_ACCOUNTS_MANAGE_PATH}
          onClick={(e) => {
            e.stopPropagation();
            onManage?.();
          }}
          sx={{ minWidth: 0, px: 0.5, typography: "s2" }}
        >
          Manage →
        </Button>
      </Stack>
      {shown.slice(0, MAX_ROWS).map((m) => (
        <ButtonBase
          key={m.id}
          data-testid={`connected-model-option-${m.id}`}
          onClick={(e) => {
            e.stopPropagation();
            onTest?.(m, connectedModels);
          }}
          sx={{
            width: "100%",
            justifyContent: "space-between",
            gap: 1,
            px: "6px",
            py: 0.75,
            borderRadius: 0.5,
            textAlign: "left",
            "&:hover": { bgcolor: "action.hover" },
          }}
        >
          <Box sx={{ minWidth: 0 }}>
            <Typography typography="s1" noWrap sx={{ display: "block" }}>
              {m.displayName}
            </Typography>
            <Typography
              typography="s3"
              color="text.secondary"
              noWrap
              sx={{ display: "block" }}
            >
              {m.providerLabel} · {m.accountCount}{" "}
              {m.accountCount === 1 ? "account" : "accounts"}
            </Typography>
          </Box>
          <Typography
            typography="s2"
            color="primary.main"
            fontWeight="fontWeightMedium"
            sx={{ flexShrink: 0 }}
          >
            Test
          </Typography>
        </ButtonBase>
      ))}
      {shown.length > MAX_ROWS && (
        <Typography
          typography="s3"
          color="text.secondary"
          sx={{ px: "6px", py: 0.5, display: "block" }}
        >
          {`${shown.length - MAX_ROWS} more — search to narrow, or open Connected Accounts.`}
        </Typography>
      )}
    </Box>
  );
}

ConnectedModelsPickerSection.propTypes = {
  enabled: PropTypes.bool,
  search: PropTypes.string,
  onTest: PropTypes.func,
  onManage: PropTypes.func,
  sx: PropTypes.object,
};
