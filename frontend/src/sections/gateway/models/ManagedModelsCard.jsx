import React, { useContext } from "react";
import PropTypes from "prop-types";
import { QueryClientContext } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  Divider,
  Skeleton,
  Stack,
  Switch,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import { creditKeys } from "src/sections/settings/BillingV2/gateway-credits/api";
import { CREDITS_ANCHOR } from "src/sections/settings/BillingV2/gateway-credits/links";

import { GatewayContext } from "../context/GatewayContext";
import GatewayAdminOnly from "../components/GatewayAdminOnly";
import { GatewayStatusChip } from "../components/frame";
import { GATEWAY_CONFIG_QUERY_KEY } from "../providers/hooks/gatewayConfigCache";
import { SavedButNotAppliedError } from "../providers/hooks/useGatewayConfig";
import { formatBalance } from "../utils/formatters";
import {
  saveErrorMessage,
  useSetManagedDataCollection,
} from "./hooks/useManagedModels";

const CARD_TITLE = "Model usage balance (USD)";
const BILLING_HREF = `${paths.dashboard.settings.billing}#${CREDITS_ANCHOR}`;

const Stat = ({ label, value, color }) => (
  <Box sx={{ minWidth: 0 }}>
    <Typography typography="s2" color="text.secondary" noWrap component="div">
      {label}
    </Typography>
    <Typography
      typography="s1"
      fontWeight="fontWeightMedium"
      color={color || "text.primary"}
      noWrap
      component="div"
      sx={{ fontVariantNumeric: "tabular-nums" }}
    >
      {value}
    </Typography>
  </Box>
);

Stat.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.node.isRequired,
  color: PropTypes.string,
};

// The org's always-active USD usage balance, in one calm strip above the
// catalog. Requests are billed at provider list prices. The balance is cut to
// the cent (never rounded up).
const ManagedModelsCard = ({
  status,
  isLoading,
  error,
  onRetry,
  gatewayId,
  canWrite,
}) => {
  const queryClient = useContext(QueryClientContext);
  const gatewayContext = useContext(GatewayContext);
  const dataCollectionMutation = useSetManagedDataCollection();

  if (isLoading) {
    return <Skeleton variant="rounded" height={64} />;
  }

  if (error || !status) {
    return (
      <Alert
        severity="error"
        action={
          <Button
            variant="outlined"
            color="inherit"
            size="small"
            onClick={onRetry}
          >
            Try again
          </Button>
        }
      >
        Couldn&apos;t load your model usage balance.
      </Alert>
    );
  }

  // A self-hosted deployment without hosted gateway models renders nothing:
  // zero cloud-billing copy, zero Add funds CTA, zero outbound calls.
  if (!status.available) return null;

  // On a self-hosted gateway with its own operator-managed provider, an org
  // whose stored config is disabled must not see a false Enabled state or
  // cloud Add funds CTA. Hosted deployments always return enabled: true.
  if (status.enabled === false) {
    return (
      <Alert severity="info">
        <Typography typography="s2" component="p">
          Model usage balance is off for this organization.
        </Typography>
        <Typography typography="s2" component="p">
          Ask your gateway administrator to enable it. Requests through your own
          provider keys keep working.
        </Typography>
      </Alert>
    );
  }

  const cachedCredits = queryClient?.getQueryData(creditKeys.summary)?.data
    ?.result;
  // Show self-serve Add funds only when credit purchase is available (cloud
  // billing or explicit billing_available=true), never on standalone
  // operator-granted deployments where credits cannot be purchased.
  const canPurchase =
    typeof status.billing_available === "boolean"
      ? status.billing_available
      : typeof cachedCredits?.billing_available === "boolean"
        ? cachedCredits.billing_available
        : gatewayContext?.deploymentModeConfirmed
          ? gatewayContext.hosted === true
          : true;
  const rawBalance =
    status.balance_usd ??
    status.available_usd ??
    status.available_balance_usd ??
    status.balance ??
    status.credits_usd ??
    cachedCredits?.available_usd ??
    cachedCredits?.balance_usd;
  const balance =
    rawBalance != null && rawBalance !== "" ? Number(rawBalance) : NaN;
  const outOfCredit = Number.isFinite(balance) && balance <= 0;
  const balanceDisplay =
    rawBalance != null && rawBalance !== ""
      ? formatBalance(rawBalance)
      : "$0.00";

  // The live status first: the saved config in the cache can be older. When
  // neither has the value it is unknown, never shown as off.
  const savedConfig = gatewayId
    ? queryClient?.getQueryData([GATEWAY_CONFIG_QUERY_KEY, gatewayId])
    : null;
  const allowDataCollection =
    status.allow_data_collection ??
    savedConfig?.managed_models?.allow_data_collection;
  const dataCollectionUnknown = typeof allowDataCollection !== "boolean";

  const saveDataCollection = (allow) => {
    dataCollectionMutation.mutate(
      { gatewayId, allowDataCollection: allow },
      {
        onSuccess: (result) => {
          if (result?.gateway_synced === false) {
            enqueueSnackbar(new SavedButNotAppliedError(result).message, {
              variant: "warning",
            });
            return;
          }
          enqueueSnackbar("Data-collection policy updated", {
            variant: "success",
          });
        },
        onError: (err) => {
          enqueueSnackbar(
            saveErrorMessage(
              err,
              "Failed to update the data-collection policy",
            ),
            { variant: "error" },
          );
        },
      },
    );
  };

  return (
    <Stack spacing={1}>
      <Box
        sx={{
          border: 1,
          borderColor: "divider",
          borderRadius: 1,
          px: 2,
          py: 1.5,
          display: "flex",
          flexDirection: "column",
          gap: 1.5,
        }}
      >
        <Stack
          direction={{ xs: "column", md: "row" }}
          spacing={{ xs: 1.5, md: 2 }}
          alignItems={{ xs: "stretch", md: "center" }}
          justifyContent="space-between"
        >
          <Box sx={{ minWidth: 0, flex: 1 }}>
            <Stack direction="row" spacing={1} alignItems="center" mb={0.25}>
              <Typography typography="s1" fontWeight="fontWeightMedium">
                {CARD_TITLE}
              </Typography>
              <GatewayStatusChip tone="healthy" label="Enabled" />
            </Stack>
            <Typography typography="s2" color="text.secondary">
              Call eligible catalog models with one Future AGI key, billed at
              the provider list price and drawn from your organization&apos;s
              model usage balance (USD).
            </Typography>
          </Box>

          <Stack
            direction="row"
            alignItems="center"
            flexWrap="wrap"
            useFlexGap
            columnGap={2.5}
            rowGap={1}
            divider={<Divider orientation="vertical" flexItem />}
            sx={{ flexShrink: 0 }}
          >
            <Stat
              label="Usage balance (USD)"
              value={balanceDisplay}
              color={outOfCredit ? "warning.main" : undefined}
            />
            {canWrite && canPurchase && (
              <Button
                component={RouterLink}
                href={BILLING_HREF}
                variant="contained"
                color="primary"
                size="small"
                sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
              >
                Add funds
              </Button>
            )}
          </Stack>
        </Stack>

        <Divider />
        <Stack
          direction="row"
          spacing={2}
          alignItems="center"
          justifyContent="space-between"
        >
          <Box sx={{ minWidth: 0 }}>
            <Typography typography="s2" fontWeight="fontWeightMedium">
              Allow unverified data-collection catalogs
            </Typography>
            <Typography typography="s2" color="text.secondary">
              Off by default (zero data collection enforced). Turn on only if
              your organization permits routing to catalogs whose per-endpoint
              data-collection policy is unreported.
            </Typography>
          </Box>
          {dataCollectionUnknown ? (
            // A switch would have to show on or off, and an unchecked one
            // could only turn collection on. Both choices stay reachable.
            <Stack
              direction="row"
              spacing={1}
              alignItems="center"
              sx={{ flexShrink: 0 }}
            >
              <GatewayStatusChip tone="neutral" label="Unknown" />
              {canWrite &&
                [false, true].map((allow) => (
                  <Button
                    key={String(allow)}
                    size="small"
                    variant="outlined"
                    disabled={dataCollectionMutation.isPending}
                    onClick={() => saveDataCollection(allow)}
                    aria-label={`Turn ${allow ? "on" : "off"} unverified data-collection catalogs`}
                  >
                    {allow ? "Turn on" : "Turn off"}
                  </Button>
                ))}
            </Stack>
          ) : (
            <GatewayAdminOnly allowed={Boolean(canWrite)}>
              <Switch
                size="small"
                checked={allowDataCollection}
                disabled={!canWrite || dataCollectionMutation.isPending}
                onChange={(event) => saveDataCollection(event.target.checked)}
                inputProps={{
                  "aria-label": "Allow unverified data-collection catalogs",
                  "data-testid": "managed-allow-data-collection-switch",
                }}
              />
            </GatewayAdminOnly>
          )}
        </Stack>
      </Box>
      {outOfCredit && (
        <Alert severity="warning">
          {!canPurchase
            ? "Your model usage balance is $0.00, so the gateway refuses requests to gateway-billed models (HTTP 402). Ask your deployment administrator to grant credits; your own provider keys still work."
            : canWrite
              ? "Your model usage balance is $0.00, so the gateway refuses requests to gateway-billed models (HTTP 402). Select Add funds to top up; your own provider keys still work."
              : "Your model usage balance is $0.00, so the gateway refuses requests to gateway-billed models (HTTP 402). Ask an organization Owner or Admin to add funds under Settings > Billing; your own provider keys still work."}
        </Alert>
      )}
    </Stack>
  );
};

ManagedModelsCard.propTypes = {
  status: PropTypes.shape({
    available: PropTypes.bool,
    enabled: PropTypes.bool,
    allow_data_collection: PropTypes.bool,
    billing_available: PropTypes.bool,
    balance_usd: PropTypes.number,
    available_usd: PropTypes.number,
    available_balance_usd: PropTypes.number,
    balance: PropTypes.number,
    credits_usd: PropTypes.number,
  }),
  isLoading: PropTypes.bool,
  error: PropTypes.object,
  onRetry: PropTypes.func,
  gatewayId: PropTypes.string,
  canWrite: PropTypes.bool,
};

export default ManagedModelsCard;
