import React, {
  useCallback,
  useEffect,
  useImperativeHandle,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import CircularProgress from "@mui/material/CircularProgress";
import Popper from "@mui/material/Popper";
import Typography from "@mui/material/Typography";
import useMediaQuery from "@mui/material/useMediaQuery";
import { alpha, useTheme } from "@mui/material/styles";

import Iconify from "src/components/iconify";
import { RouterLink } from "src/routes/components";
import { ROW_HEIGHT } from "src/theme/sizes";
import { paths } from "src/routes/paths";

import { GatewayGrid, GatewayStatusChip } from "../../components/frame";
import { GatewayIcon } from "../../shell/gateway-icons";
import {
  loadColumnState,
  migrateColumnState,
  saveColumnState,
} from "../../components/frame/column-state";
import {
  APP_STATUS,
  READINESS_STATUS,
  appAuthBadge,
  appAuthText,
  appOneClickMode,
  appToolCount,
  categoryLabel,
  hasStructuredAuthCapabilities,
  hasTriggers,
  heldBadgeLabel,
  heldReason,
  isManagedInstantApp,
  currentProvider,
  searchMatch,
  tierBadge,
} from "../catalog-model";
import {
  formatManagedPrice,
  MANAGED_PRICE_UNAVAILABLE_LABEL,
  resolveManagedPricing,
} from "../managed-pricing";
import { CUSTOM_SERVER_HREF } from "../links";
import AppLogo from "./AppLogo";
import { AppStatusChip, TierBadge } from "./chips";
import { ConnectionScopeBadge } from "./ConnectionScopePicker";
import {
  isAppConnected,
  resolveConnectionScope,
  resolveOwnerLabel,
} from "../connection-scope";
import { resolveTileOwnership } from "../connector-ownership";
import { PageLink } from "../../components/frame";

// An app not added yet sorts as available whether its cell shows Connect or
// Ready to connect.
const REMOVAL_HELD = "removal_held";
const STATUS_ORDER = {
  [REMOVAL_HELD]: 1,
  connected: 0,
  needs_key: 1,
  not_connected: 1,
  off: 2,
  available: 3,
  coming_soon: 4,
};
const STATE_KEY = "gateway-integrations-grid-v2";
const PREVIOUS_STATE_KEY = "gateway-integrations-grid";
const DROPPED_KEYS = new Set(["sort", "sortIndex"]);
const carriedLayout = (state) =>
  state
    .filter((col) => col && typeof col === "object")
    .map((col) =>
      Object.fromEntries(
        Object.entries(col).filter(([key]) => !DROPPED_KEYS.has(key)),
      ),
    );
const FEATURED_APPS = ["github", "slack", "notion"];
const CARD_PAGE_SIZE = 48;

const CONTROL = {
  minHeight: "44px",
  minWidth: "44px",
  maxWidth: "100%",
  overflowWrap: "anywhere",
  "&:focus-visible, &.Mui-focusVisible": {
    outline: "2px solid",
    outlineColor: "border.focus",
    outlineOffset: 2,
  },
};
const ROW_STYLE = { cursor: "pointer" };
const ROW_FOCUS = {
  outline: "2px solid",
  outlineColor: "border.focus",
  outlineOffset: -2,
};
const WRAP_TEXT = { whiteSpace: "normal", overflowWrap: "anywhere" };
const isHeld = (data) => data?.status === APP_STATUS.COMING_SOON;
const NOT_THE_USER = new Set([
  "gridOptionsChanged",
  "flex",
  "gridInitializing",
]);
const MATCH_REASON = "__matchReason";
const rowStatus = (data) => {
  if (data?.removalHeld) return REMOVAL_HELD;
  return (
    data?.readiness?.status ??
    (isHeld(data) ? APP_STATUS.COMING_SOON : APP_STATUS.AVAILABLE)
  );
};
const authText = (app) => {
  if (hasStructuredAuthCapabilities(app)) {
    const badge = appAuthBadge(app);
    if (badge) return badge.label;
  }
  return appAuthText(app).replace(/\bsign-in\b/gi, "Sign in");
};
const categoryText = (id) => categoryLabel(id);
const byReadiness = (a, b) => (STATUS_ORDER[a] ?? 1) - (STATUS_ORDER[b] ?? 1);
const VALUE_SEPARATOR = "\u0000";
const appCellValue = ({ data }) =>
  `${data?.name ?? ""}${VALUE_SEPARATOR}${data?.[MATCH_REASON] ?? ""}`;
const nameOf = (value) => String(value ?? "").split(VALUE_SEPARATOR)[0];
const byAppName = (a, b) =>
  nameOf(a).localeCompare(nameOf(b), undefined, { sensitivity: "base" });

const sortsOf = (api) =>
  api.getColumnState().map(({ colId, sort, sortIndex }) => ({
    colId,
    sort: sort ?? null,
    sortIndex: sortIndex ?? null,
  }));

function useRelevanceOrder(api, ranking, stateKey, onSorted) {
  const rankingNow = useRef(ranking);
  rankingNow.current = ranking;
  const order = useRef({ active: false, before: null });

  const start = useCallback((gridApi) => {
    order.current = {
      active: true,
      before: sortsOf(gridApi),
    };
    gridApi.applyColumnState({ defaultState: { sort: null } });
  }, []);

  useEffect(() => {
    const gridApi = api.current;
    if (!gridApi) return;
    if (ranking && !order.current.active) {
      start(gridApi);
    } else if (!ranking && order.current.active) {
      const { before } = order.current;
      order.current = { active: false, before: null };
      if (before) gridApi.applyColumnState({ state: before });
    }
  }, [api, ranking, start]);

  const onGridReady = useCallback(
    (event) => {
      api.current = event.api;
      const saved = loadColumnState(stateKey);
      if (saved)
        event.api.applyColumnState({
          state: saved
            .filter((column) => column && typeof column === "object")
            .map(({ pinned, ...column }) => column),
        });
      if (rankingNow.current) start(event.api);
    },
    [api, start, stateKey],
  );

  const remember = useCallback(
    (event) => {
      if (event.finished === false || NOT_THE_USER.has(event.source)) return;
      if (event.type === "sortChanged") {
        if (event.source === "api") return;
        if (order.current.active) {
          event.api.applyColumnState({ defaultState: { sort: null } });
          return;
        }
        onSorted(sortsOf(event.api).some(({ sort }) => Boolean(sort)));
      }
      if (!stateKey) return;
      let state = event.api.getColumnState();
      const { active, before } = order.current;
      if (active && before) {
        const kept = new Map(before.map((col) => [col.colId, col]));
        state = state.map((col) => ({
          ...col,
          sort: kept.get(col.colId)?.sort ?? null,
          sortIndex: kept.get(col.colId)?.sortIndex ?? null,
        }));
      }
      saveColumnState(stateKey, state);
    },
    [onSorted, stateKey],
  );

  return {
    onGridReady,
    onSortChanged: remember,
    onColumnResized: remember,
    onColumnMoved: remember,
    onColumnVisible: remember,
  };
}

function AppFacts({ data }) {
  const description = data.description?.trim() || "Capability not listed";
  return (
    <Box sx={{ minWidth: 0, py: 0.75 }}>
      <Typography typography="s1" fontWeight="fontWeightMedium" sx={WRAP_TEXT}>
        {data.name}
      </Typography>
      <Typography typography="s2" color="text.secondary" sx={WRAP_TEXT}>
        {description}
      </Typography>
      {data[MATCH_REASON] && (
        <Typography typography="s2" color="text.secondary" sx={WRAP_TEXT}>
          {data[MATCH_REASON]}
        </Typography>
      )}
    </Box>
  );
}
AppFacts.propTypes = { data: PropTypes.object.isRequired };

function AppCell({ data }) {
  return (
    <Box
      data-catalog-app={data.id}
      sx={{
        display: "flex",
        alignItems: "center",
        gap: 1.25,
        minWidth: 0,
        minHeight: 52,
      }}
    >
      <AppLogo app={data} size={32} />
      <AppFacts data={data} />
    </Box>
  );
}
AppCell.propTypes = { data: PropTypes.object.isRequired };

function CustomServerLink({ narrow = false }) {
  return (
    <PageLink
      color="text.link"
      to={CUSTOM_SERVER_HREF}
      data-custom-server
      sx={{
        ...WRAP_TEXT,
        ...(narrow && {
          ...CONTROL,
          display: "inline-flex",
          position: "relative",
          zIndex: 1,
          alignItems: "center",
        }),
      }}
    >
      Use a custom MCP server
    </PageLink>
  );
}
CustomServerLink.propTypes = { narrow: PropTypes.bool };

function rowAction(data, { canConnect, switchState, narrow }) {
  const { name } = data;
  if (data.removalHeld)
    return { text: "View details", label: `View details for ${name}` };
  if (data.recentlyConnected) {
    return {
      text: "Try a tool",
      label: `Try a tool for ${name}`,
      tryTool: true,
    };
  }
  if (!isHeld(data) && switchState === "on" && data.hasUnsignedStart) {
    return { text: "Sign in", label: `Sign in to ${name}` };
  }
  const oneClickMode = appOneClickMode(data);
  if (
    !isHeld(data) &&
    canConnect &&
    data.providers?.length > 0 &&
    !data.servers?.length &&
    !data.providers?.some((provider) => provider.connect?.configured === true)
  ) {
    if (switchState === "off")
      return { text: "View setup", label: `View setup for ${name}` };
    if (switchState === "on" && !narrow) {
      if (oneClickMode === "instant" || oneClickMode === "no_auth") {
        return {
          text: "Enable",
          label: `Enable ${name}`,
          quickConnect: true,
          mode: oneClickMode,
        };
      }
      if (oneClickMode === "oauth_platform" || oneClickMode === "oauth_dcr") {
        return {
          text: "Connect",
          label: `Connect ${name}`,
          quickConnect: true,
          mode: oneClickMode,
        };
      }
      return { text: "Connect", label: `Connect ${name}` };
    }
  }
  return { text: "View details", label: `View details for ${name}` };
}

function RowStatus({ data, narrow = false, readyLabel = false }) {
  const { readiness } = data;
  const status = rowStatus(data);
  if (status === REMOVAL_HELD)
    return (
      <GatewayStatusChip
        tone="warning"
        label="Removal not confirmed"
        showIcon={!narrow}
      />
    );
  const saved = readiness?.methods.some((method) => method.savedSetup);
  const primary = readiness?.primary;
  let label;
  if (isHeld(data)) label = heldBadgeLabel(data);
  else if (status === APP_STATUS.AVAILABLE) {
    label = readyLabel ? "Ready to connect" : "No connection shown";
  } else if (
    status === READINESS_STATUS.NOT_SIGNED_IN ||
    status === READINESS_STATUS.UNCHECKED
  ) {
    label =
      primary?.method?.endsWith("_oauth") && saved
        ? status === READINESS_STATUS.NOT_SIGNED_IN && data.hasUnsignedStart
          ? "Setup saved · Needs sign-in"
          : "Sign-in server saved"
        : undefined;
  }
  // Only the chip's own box and label are restyled. A rule on every span
  // also reached the chip's 8 px status dot and collapsed it to no height:
  // the dot vanished but kept its width and gap, so the label sat about
  // 14 px in from the content edge. The short available-state label ("Ready
  // to connect", "No connection shown") stays on one line on a desktop row
  // or card; any longer label may wrap, never cut.
  const singleLine = !narrow && status === APP_STATUS.AVAILABLE;
  return (
    <Box
      sx={{
        minWidth: 0,
        display: "flex",
        flexDirection: "column",
        alignItems: "flex-start",
        justifyContent: "center",
        gap: 0.25,
        "& > span": singleLine ? {} : { height: "auto", minHeight: 20 },
        "& > span > .MuiTypography-root": singleLine
          ? { whiteSpace: "nowrap" }
          : {
              whiteSpace: "normal",
              overflowWrap: "anywhere",
              overflow: "visible",
              textOverflow: "clip",
            },
      }}
    >
      <AppStatusChip status={status} label={label} showIcon={!narrow} />
      {saved && (isHeld(data) || status === APP_STATUS.OFF) && (
        <Typography typography="s2" color="text.secondary" sx={WRAP_TEXT}>
          Saved connection
        </Typography>
      )}
      {primary?.stored && primary.detail && (
        <Typography typography="s2" color="text.secondary" sx={WRAP_TEXT}>
          {primary.detail}
        </Typography>
      )}
    </Box>
  );
}
RowStatus.propTypes = {
  data: PropTypes.object.isRequired,
  narrow: PropTypes.bool,
  readyLabel: PropTypes.bool,
};

function MetaPill({ children, icon, dataCol }) {
  return (
    <Box
      component="span"
      data-col={dataCol}
      sx={(theme) => ({
        display: "inline-flex",
        alignItems: "center",
        gap: 0.5,
        px: 1,
        py: 0.25,
        borderRadius: "9999px",
        border: "1px solid",
        borderColor: "divider",
        bgcolor: alpha(
          theme.palette.text.primary,
          theme.palette.mode === "dark" ? 0.05 : 0.03,
        ),
        color: "text.secondary",
        typography: "s3",
        fontWeight: 500,
        whiteSpace: "nowrap",
        maxWidth: "100%",
      })}
    >
      {icon && <GatewayIcon name={icon} size={12} aria-hidden />}
      <Box
        component="span"
        sx={{
          overflow: "hidden",
          textOverflow: "ellipsis",
          whiteSpace: "nowrap",
        }}
      >
        {children}
      </Box>
    </Box>
  );
}

MetaPill.propTypes = {
  children: PropTypes.node.isRequired,
  icon: PropTypes.string,
  dataCol: PropTypes.string,
};

function ConnectorCard({
  data,
  action,
  canCustomServer,
  onOpen,
  onOpenUsage,
  onQuickConnect,
  onTryTool,
  connecting = false,
  readyLabel,
}) {
  const category = categoryText(data.ee_category);
  const auth = isHeld(data) ? null : authText(data);
  const toolCount = appToolCount(data);
  const held = isHeld(data);
  const provider = currentProvider(data);
  const oneClickMode = appOneClickMode(data);
  const managedInstant = isManagedInstantApp(data);
  const managedPricing = managedInstant
    ? resolveManagedPricing(data, provider)
    : null;
  const managedPriceLabel = managedInstant
    ? formatManagedPrice(managedPricing) || MANAGED_PRICE_UNAVAILABLE_LABEL
    : null;
  const connected =
    rowStatus(data) === APP_STATUS.CONNECTED || Boolean(data.recentlyConnected);
  const triggersAvailable = !held && hasTriggers(data);
  const description = data.description?.trim() || "Capability not listed";
  const isDirectQuickConnect =
    Boolean(action.quickConnect) && typeof onQuickConnect === "function";
  const isEnableAction =
    action.mode === "instant" || action.mode === "no_auth";

  return (
    <Box
      component="article"
      data-testid={`row-${data.id}`}
      data-catalog-row={data.id}
      onClick={(event) => {
        if (!event.target.closest("button, a, [data-tier-help]")) onOpen(data);
      }}
      sx={(theme) => ({
        position: "relative",
        display: "flex",
        flexDirection: "column",
        gap: 1.25,
        p: 2,
        borderRadius: 1.5,
        border: "1px solid",
        borderColor: connected
          ? alpha(theme.palette.success.main, 0.45)
          : "divider",
        bgcolor: "background.paper",
        cursor: "pointer",
        minWidth: 0,
        height: "100%",
        transition: "border-color 150ms ease, background-color 150ms ease",
        "&:hover": {
          borderColor: connected ? "success.main" : "text.secondary",
          bgcolor: alpha(
            theme.palette.primary.main,
            theme.palette.mode === "dark" ? 0.05 : 0.02,
          ),
        },
        "&:has([data-catalog-app]:focus-visible)": ROW_FOCUS,
      })}
    >
      {/* Top row: Icon + Name + Tier */}
      <Box
        data-col="app"
        data-catalog-app={data.id}
        tabIndex={-1}
        sx={{
          display: "flex",
          alignItems: "flex-start",
          justifyContent: "space-between",
          gap: 1.25,
          minWidth: 0,
        }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1.25,
            minWidth: 0,
            flex: 1,
          }}
        >
          <AppLogo app={data} size={40} />
          <Box sx={{ minWidth: 0, flex: 1 }}>
            <Typography
              typography="s1"
              fontWeight="fontWeightMedium"
              color="text.primary"
              noWrap
            >
              {data.name}
            </Typography>
            {data.vendor?.name &&
              data.vendor.name.toLowerCase() !== data.name.toLowerCase() && (
                <Typography typography="s3" color="text.secondary" noWrap>
                  {data.vendor.name}
                </Typography>
              )}
          </Box>
        </Box>
        {!data.tierShared && (
          <Box data-col="tier" sx={{ flexShrink: 0, pt: 0.25 }}>
            <TierBadge provider={provider} connected={connected} />
          </Box>
        )}
      </Box>

      {/* Metadata pills: Category + Auth + Tool count */}
      {!held && (
        <Box
          sx={{
            display: "flex",
            flexWrap: "wrap",
            alignItems: "center",
            gap: 0.625,
            minWidth: 0,
          }}
        >
          {category && <MetaPill dataCol="category">{category}</MetaPill>}
          {oneClickMode === "oauth_dcr" || oneClickMode === "oauth_platform" ? (
            <MetaPill dataCol="auth" icon="keys">
              1-Click OAuth
            </MetaPill>
          ) : auth ? (
            <MetaPill dataCol="auth" icon="keys">
              {auth}
            </MetaPill>
          ) : null}
          {managedPriceLabel && (
            <MetaPill dataCol="pricing">{managedPriceLabel}</MetaPill>
          )}
          {managedPricing?.free_on_failure && (
            <MetaPill dataCol="free-on-failure">Free on failure</MetaPill>
          )}
          {toolCount > 0 && (
            <MetaPill icon="cache">
              {toolCount} {toolCount === 1 ? "tool" : "tools"}
            </MetaPill>
          )}
          {triggersAvailable && <MetaPill dataCol="triggers">Triggers</MetaPill>}
          {Array.isArray(data.connectionMethods) &&
            data.connectionMethods.length > 1 && (
              <MetaPill dataCol="methods" icon="routing">
                {data.connectionMethods.length} connection methods
              </MetaPill>
            )}
          {connected || isAppConnected(data) ? (
            <ConnectionScopeBadge
              scope={resolveConnectionScope(data)}
              ownerLabel={resolveOwnerLabel(data)}
            />
          ) : (
            (() => {
              const ownership = resolveTileOwnership(data);
              return ownership ? (
                <MetaPill dataCol="ownership">{ownership.tileLabel}</MetaPill>
              ) : null;
            })()
          )}
        </Box>
      )}

      {/* Description */}
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Typography
          typography="s2"
          color="text.secondary"
          sx={{
            display: "-webkit-box",
            WebkitLineClamp: 2,
            WebkitBoxOrient: "vertical",
            overflow: "hidden",
            lineHeight: 1.5,
            minHeight: "3em",
          }}
        >
          {description}
        </Typography>
        {data[MATCH_REASON] && (
          <Typography typography="s3" color="text.secondary" sx={{ mt: 0.5 }}>
            {data[MATCH_REASON]}
          </Typography>
        )}
        {Array.isArray(data.connectionMethods) &&
          data.connectionMethods.length > 1 && (
            <Box
              data-testid={`card-connection-methods-${data.id}`}
              sx={{
                mt: 0.75,
                display: "flex",
                flexDirection: "column",
                gap: 0.5,
              }}
            >
              {data.connectionMethods.map((method) => (
                <Box
                  key={method.id}
                  data-testid={`card-method-${method.id}`}
                  sx={(theme) => ({
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    gap: 1,
                    px: 1,
                    py: 0.5,
                    borderRadius: 1,
                    border: "1px solid",
                    borderColor: "divider",
                    bgcolor: alpha(
                      theme.palette.text.primary,
                      theme.palette.mode === "dark" ? 0.04 : 0.02,
                    ),
                    minWidth: 0,
                  })}
                >
                  <Box sx={{ minWidth: 0, flex: 1 }}>
                    <Typography
                      typography="s3"
                      fontWeight="fontWeightMedium"
                      color="text.primary"
                      noWrap
                    >
                      {method.name}
                    </Typography>
                    <Typography
                      typography="s3"
                      color="text.secondary"
                      sx={{
                        display: "block",
                        overflow: "hidden",
                        textOverflow: "ellipsis",
                        whiteSpace: "nowrap",
                      }}
                    >
                      {method.runtime || method.auth}
                    </Typography>
                  </Box>
                  <GatewayStatusChip
                    tone={method.ready ? "healthy" : "neutral"}
                    label={method.ready ? "Ready" : "Unavailable"}
                    showIcon={false}
                  />
                </Box>
              ))}
            </Box>
          )}
        {held && (
          <Typography
            data-col="auth"
            typography="s2"
            color="text.secondary"
            sx={{ mt: 0.75, ...WRAP_TEXT }}
          >
            {heldReason(data)}
            {canCustomServer && (
              <>
                {" "}
                <CustomServerLink />
              </>
            )}
          </Typography>
        )}
      </Box>

      {/* Card footer: the status flush with the content's left edge and the
          action's label flush with its right edge, both on one centre line. */}
      <Box
        data-col="status"
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 1,
          minHeight: 32,
          pt: 1.25,
          mt: "auto",
          borderTop: "1px solid",
          borderColor: "divider",
          minWidth: 0,
        }}
      >
        <Box
          sx={{
            minWidth: 0,
            flex: "1 1 auto",
            display: "flex",
            alignItems: "center",
          }}
        >
          {data.recentlyConnected && rowStatus(data) !== APP_STATUS.CONNECTED ? (
            <AppStatusChip status={APP_STATUS.CONNECTED} />
          ) : (
            <RowStatus data={data} readyLabel={readyLabel} />
          )}
        </Box>
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 0.75,
            flexShrink: 0,
          }}
        >
          {(connected || isAppConnected(data)) && (
            <>
              {typeof onTryTool === "function" && (
                <Button
                  size="small"
                  variant="outlined"
                  color="success"
                  data-testid={`connector-try-btn-${data.id}`}
                  aria-label={`Try a tool for ${data.name}`}
                  onClick={(event) => {
                    event.stopPropagation();
                    onTryTool(data);
                  }}
                  sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
                >
                  Try a tool
                </Button>
              )}
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                component={RouterLink}
                href={`${paths.dashboard.gateway.connectors}?hub=calls&sub=analytics&connector_id=${encodeURIComponent(data.id)}`}
                data-testid={`connector-usage-btn-${data.id}`}
                aria-label={`View usage and logs for ${data.name}`}
                onClick={(event) => {
                  event.stopPropagation();
                  if (onOpenUsage) {
                    event.preventDefault();
                    onOpenUsage(data);
                  }
                }}
                sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
              >
                Usage and logs
              </Button>
            </>
          )}
          {!action.tryTool && (
            <Button
              size="small"
              variant="outlined"
              color="primary"
              disabled={connecting}
              aria-label={action.label}
              data-app-action
              data-testid={
                isDirectQuickConnect
                  ? `quick-connect-btn-${data.id}`
                  : undefined
              }
              startIcon={
                connecting ? (
                  <CircularProgress size={12} color="inherit" />
                ) : isDirectQuickConnect && isEnableAction ? (
                  <Iconify icon="solar:bolt-linear" width={13} />
                ) : undefined
              }
              onClick={(event) => {
                event.stopPropagation();
                if (isDirectQuickConnect) {
                  onQuickConnect(data);
                } else {
                  onOpen(data);
                }
              }}
              sx={{
                flexShrink: 0,
                whiteSpace: "nowrap",
                "&.MuiButton-outlined": { borderColor: "border.control" },
                // Flush with the card's content right edge and divider end.
                "&.MuiButton-text": {
                  px: 0,
                  minWidth: 0,
                  mr: 0,
                  "& .MuiButton-endIcon": { ml: 0.5, mr: 0 },
                },
                "&:focus-visible, &.Mui-focusVisible": {
                  outline: "2px solid",
                  outlineColor: "border.focus",
                  outlineOffset: 2,
                },
              }}
            >
              {connecting
                ? isEnableAction
                  ? "Enabling…"
                  : "Connecting…"
                : action.text}
            </Button>
          )}
        </Box>
      </Box>
    </Box>
  );
}

ConnectorCard.propTypes = {
  data: PropTypes.object.isRequired,
  action: PropTypes.object.isRequired,
  canCustomServer: PropTypes.bool,
  onOpen: PropTypes.func.isRequired,
  onOpenUsage: PropTypes.func,
  onQuickConnect: PropTypes.func,
  onTryTool: PropTypes.func,
  connecting: PropTypes.bool,
  readyLabel: PropTypes.bool,
};

function NarrowAppRow({ data, action, canCustomServer, onOpen }) {
  const category = categoryText(data.ee_category);
  const auth = authText(data);
  const tier =
    !data.tierShared &&
    tierBadge(currentProvider(data), {
      connected: rowStatus(data) === APP_STATUS.CONNECTED,
    });
  const held = isHeld(data);
  return (
    <Box
      component="li"
      data-testid={`row-${data.id}`}
      data-catalog-row={data.id}
      onClick={(event) => {
        if (!event.target.closest("button, a")) onOpen(data);
      }}
      sx={{
        position: "relative",
        cursor: "pointer",
        borderBottom: "1px solid",
        borderColor: "divider",
        display: "grid",
        gridTemplateColumns: "32px minmax(0, 1fr)",
        columnGap: 1.25,
        px: 1,
        py: 1.25,
        minWidth: 0,
        "&:has([data-catalog-app]:focus)": ROW_FOCUS,
      }}
    >
      <AppLogo app={data} size={32} />
      <Box
        sx={{ display: "flex", flexDirection: "column", gap: 0.5, minWidth: 0 }}
      >
        <AppFacts data={data} />
        {category && (
          <Typography typography="s2" color="text.secondary" sx={WRAP_TEXT}>
            Category: {category}
          </Typography>
        )}
        {auth && (
          <Typography typography="s2" color="text.secondary" sx={WRAP_TEXT}>
            Auth: {auth}
          </Typography>
        )}
        {!held &&
          (() => {
            const ownership = resolveTileOwnership(data);
            return ownership ? (
              <Typography
                typography="s2"
                color="text.secondary"
                sx={WRAP_TEXT}
                data-col="ownership"
              >
                Access: {ownership.tileLabel}
              </Typography>
            ) : null;
          })()}
        {tier && (
          <Typography typography="s2" color="text.secondary" sx={WRAP_TEXT}>
            {tier.label}
          </Typography>
        )}
        <RowStatus data={data} narrow />
        {Array.isArray(data.connectionMethods) &&
          data.connectionMethods.length > 1 && (
            <Typography typography="s2" color="text.secondary" sx={WRAP_TEXT}>
              Connection methods:{" "}
              {data.connectionMethods
                .map(
                  (method) =>
                    `${method.name} (${method.ready ? "Ready" : "Unavailable"})`,
                )
                .join(", ")}
            </Typography>
          )}
        {held && (
          <Typography typography="s2" color="text.secondary" sx={WRAP_TEXT}>
            {heldReason(data)}
          </Typography>
        )}
        <Box
          sx={{
            display: "flex",
            flexWrap: "wrap",
            justifyContent: "space-between",
            alignItems: "center",
            gap: 0.5,
          }}
        >
          {held && canCustomServer && <CustomServerLink narrow />}
          <Button
            variant="outlined"
            data-catalog-app={data.id}
            aria-label={action.label}
            onClick={() => onOpen(data)}
            sx={{
              ...CONTROL,
              ...WRAP_TEXT,
              color: "text.link",
              ml: "auto",
              "&::after": { position: "absolute", inset: 0, content: '""' },
            }}
          >
            {action.text}
          </Button>
        </Box>
      </Box>
    </Box>
  );
}
NarrowAppRow.propTypes = {
  data: PropTypes.object.isRequired,
  action: PropTypes.object.isRequired,
  canCustomServer: PropTypes.bool,
  onOpen: PropTypes.func.isRequired,
};

// A cell's content on the row's vertical centre: rows grow to fit the App
// cell's description, and Category, Auth, Tier and Status all sit on the
// same centre line beside it.
const centred = (children) => (
  <Box
    sx={{
      display: "flex",
      alignItems: "center",
      height: "100%",
      minHeight: "inherit",
      minWidth: 0,
    }}
  >
    {children}
  </Box>
);

function TierCell({ data }) {
  if (data.tierShared) return null;
  return centred(
    <TierBadge
      provider={currentProvider(data)}
      connected={rowStatus(data) === APP_STATUS.CONNECTED}
    />,
  );
}
TierCell.propTypes = { data: PropTypes.object.isRequired };

const focusCellControl =
  (selector) =>
  ({ event }) => {
    if (event.key !== "Tab" || event.shiftKey) return false;
    const cell = event.target;
    if (cell?.getAttribute("role") !== "gridcell") return false;
    const control = cell.querySelector(selector);
    if (!control) return false;
    event.preventDefault();
    control.focus();
    return true;
  };
const focusTierHelp = focusCellControl("[data-tier-help]");
const focusCustomServer = focusCellControl("[data-custom-server]");

function ClippedFact({ value }) {
  return (
    <Box
      component="span"
      data-catalog-tooltip
      sx={{
        display: "block",
        minWidth: 0,
        overflow: "hidden",
        textOverflow: "ellipsis",
        whiteSpace: "nowrap",
      }}
    >
      {value}
    </Box>
  );
}
ClippedFact.propTypes = { value: PropTypes.string };

// Category and Auth, centred on the row like Tier and Status: the cell
// itself is a flex box (CENTRED_CELL) and its content is centred in it.
const CENTRED_CELL = { display: "flex", alignItems: "center" };
function CentredFact({ value }) {
  return centred(<ClippedFact value={value} />);
}
CentredFact.propTypes = { value: PropTypes.string };

function desktopColumns(actions, onOpen, onQuickConnect) {
  function StatusCell({ data }) {
    return (
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          height: "100%",
          width: "100%",
        }}
      >
        <RowStatus data={data} readyLabel={actions.readyLabel} />
      </Box>
    );
  }
  StatusCell.propTypes = { data: PropTypes.object.isRequired };

  function ActionCell({ data }) {
    const action = rowAction(data, actions);
    const isDirect =
      Boolean(action.quickConnect) && typeof onQuickConnect === "function";
    return (
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "flex-end",
          height: "100%",
          width: "100%",
        }}
      >
        <Button
          size="small"
          variant="outlined"
          color="primary"
          aria-label={action.label}
          data-app-action
          onClick={(event) => {
            event.stopPropagation();
            if (isDirect) onQuickConnect(data);
            else onOpen(data);
          }}
          sx={{
            ...CONTROL,
            flexShrink: 0,
            whiteSpace: "nowrap",
            "&.MuiButton-outlined": { borderColor: "border.control" },
          }}
        >
          {action.text}
        </Button>
      </Box>
    );
  }
  ActionCell.propTypes = { data: PropTypes.object.isRequired };

  function HeldCell({ data }) {
    return (
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          minHeight: 50,
          py: 0.75,
        }}
      >
        <Typography typography="s2" color="text.secondary" sx={WRAP_TEXT}>
          {heldReason(data)}
          {actions.canCustomServer && (
            <>
              {" "}
              <CustomServerLink />
            </>
          )}
        </Typography>
      </Box>
    );
  }
  HeldCell.propTypes = { data: PropTypes.object.isRequired };

  return [
    {
      colId: "app",
      headerName: "App",
      valueGetter: appCellValue,
      comparator: byAppName,
      flex: 2,
      minWidth: 220,
      cellRenderer: AppCell,
      autoHeight: true,
    },
    {
      colId: "category",
      headerName: "Category",
      valueGetter: ({ data }) => categoryText(data.ee_category),
      cellRenderer: CentredFact,
      cellStyle: CENTRED_CELL,
      minWidth: 120,
    },
    {
      colId: "auth",
      headerName: "Auth",
      valueGetter: ({ data }) => {
        if (isHeld(data)) return null;
        return authText(data);
      },
      minWidth: 130,
      autoHeight: true,
      cellStyle: CENTRED_CELL,
      suppressKeyboardEvent: focusCustomServer,
      colSpan: ({ data }) => (isHeld(data) ? 2 : 1),
      cellRendererSelector: ({ data }) => ({
        component: isHeld(data) ? HeldCell : CentredFact,
      }),
    },
    {
      colId: "tier",
      headerName: "Tier",
      valueGetter: ({ data }) =>
        (!data.tierShared && tierBadge(currentProvider(data))?.label) || "",
      cellRenderer: TierCell,
      cellStyle: CENTRED_CELL,
      suppressKeyboardEvent: focusTierHelp,
      minWidth: 115,
    },
    {
      colId: "status",
      headerName: "Status",
      valueGetter: ({ data }) => rowStatus(data),
      comparator: byReadiness,
      cellRenderer: StatusCell,
      cellStyle: CENTRED_CELL,
      autoHeight: true,
      minWidth: 150,
    },
    {
      colId: "actions",
      headerName: "Actions",
      sortable: false,
      resizable: false,
      cellRenderer: ActionCell,
      cellStyle: CENTRED_CELL,
      suppressKeyboardEvent: focusCellControl("[data-app-action]"),
      minWidth: 120,
      maxWidth: 150,
      flex: 0.6,
    },
  ];
}

const trackEnd = (api) => {
  const range = api?.getVerticalPixelRange?.();
  const last = api?.getDisplayedRowAtIndex?.(api.getDisplayedRowCount() - 1);
  return Boolean(
    range && last && last.rowTop + last.rowHeight > range.bottom + 1,
  );
};
const appOrder = (a, b) => byAppName(a.name, b.name);
const BROWSE_COLUMNS = { suppressMovable: true, lockPinned: true };
const SEARCH_COLUMNS = { ...BROWSE_COLUMNS, sortable: false };

const tooltipTarget = (target) => target?.closest?.("[data-catalog-tooltip]");
const pointerPosition = (event) => `${event.clientX}:${event.clientY}`;

function useCatalogTooltip(drawerOpen) {
  const [popup, setPopup] = useState(null);
  const timer = useRef(null);
  const pointer = useRef({ at: null, blocked: false });
  const hide = useCallback(() => {
    window.clearTimeout(timer.current);
    setPopup(null);
  }, []);
  const dismiss = useCallback(() => {
    pointer.current.blocked = true;
    hide();
  }, [hide]);
  useEffect(() => () => window.clearTimeout(timer.current), []);
  useEffect(() => {
    if (drawerOpen) dismiss();
  }, [dismiss, drawerOpen]);
  useEffect(() => {
    const move = (event) => {
      if (drawerOpen || !pointer.current.blocked) return;
      if (
        pointerPosition(event) !== pointer.current.at &&
        !tooltipTarget(event.target)
      ) {
        pointer.current.blocked = false;
      }
    };
    document.addEventListener("pointermove", move, true);
    return () => document.removeEventListener("pointermove", move, true);
  }, [drawerOpen]);
  const show = (anchor, delay = 0) => {
    hide();
    if (!anchor?.textContent || anchor.scrollWidth <= anchor.clientWidth)
      return;
    timer.current = window.setTimeout(() => {
      if (anchor.isConnected) setPopup({ anchor, label: anchor.textContent });
    }, delay);
  };
  return {
    popup: !drawerOpen && popup?.anchor.isConnected ? popup : null,
    dismiss,
    events: {
      onPointerOver: (event) => {
        const anchor = tooltipTarget(event.target);
        if (!anchor || anchor === tooltipTarget(event.relatedTarget)) return;
        if (
          drawerOpen ||
          pointer.current.blocked ||
          event.pointerType === "touch"
        )
          return;
        pointer.current.at = pointerPosition(event);
        show(anchor, 400);
      },
      onPointerOut: (event) => {
        const anchor = tooltipTarget(event.target);
        if (anchor && anchor !== tooltipTarget(event.relatedTarget)) hide();
      },
      onPointerUp: (event) => {
        if (!drawerOpen && event.pointerType === "touch")
          show(tooltipTarget(event.target));
      },
      onBlur: hide,
      onKeyDownCapture: (event) => {
        if (drawerOpen) return;
        if (event.key === "Escape" && popup) {
          event.stopPropagation();
          hide();
        } else if (event.key === "F2") {
          const anchor = event.target
            .closest("[col-id]")
            ?.querySelector("[data-catalog-tooltip]");
          if (anchor) {
            event.preventDefault();
            event.stopPropagation();
            show(anchor);
          }
        }
      },
    },
  };
}

const last = (root, selector) =>
  Array.from(root?.querySelectorAll(selector) ?? []).at(-1);
const clamp = (pixel, size, viewport) =>
  Math.max(0, Math.min(pixel, size - viewport));

function rowAtPixel(api, pixel) {
  let left = 0;
  let right = (api?.getDisplayedRowCount?.() ?? 0) - 1;
  while (left <= right) {
    const index = Math.floor((left + right) / 2);
    const row = api.getDisplayedRowAtIndex(index);
    if (row?.rowTop == null) return null;
    if (pixel < row.rowTop) right = index - 1;
    else if (pixel >= row.rowTop + row.rowHeight) left = index + 1;
    else return row;
  }
  return null;
}

function isInViewport(element, clip) {
  const { top, bottom, left, right, height, width } =
    element.getBoundingClientRect();
  const bounds = clip?.getBoundingClientRect();
  return (
    height > 0 &&
    width > 0 &&
    bottom > Math.max(0, bounds?.height ? bounds.top : 0) &&
    top <
      Math.min(window.innerHeight, bounds?.height ? bounds.bottom : Infinity) &&
    right > Math.max(0, bounds?.width ? bounds.left : 0) &&
    left < Math.min(window.innerWidth, bounds?.width ? bounds.right : Infinity)
  );
}

const liveGridApi = (main, featured) =>
  [main.current, featured.current].find(
    (grid) => grid && !grid.isDestroyed?.(),
  );

function useGridReturn(
  navigationRef,
  root,
  api,
  featuredApi,
  narrow,
  isCards,
  dismiss,
) {
  useImperativeHandle(
    navigationRef,
    () => ({
      dismiss,
      capture() {
        const viewport = last(root.current, ".ag-body-viewport");
        if (!viewport) return null;
        const top = viewport.scrollTop;
        const left =
          last(root.current, ".ag-center-cols-viewport")?.scrollLeft ?? 0;
        const row = rowAtPixel(liveGridApi(api, featuredApi), top);
        return {
          top,
          left,
          id: row?.id ?? null,
          offset: row ? top - row.rowTop : 0,
        };
      },
      restore(position) {
        dismiss();
        const viewport = last(root.current, ".ag-body-viewport");
        if (!viewport) return;
        const row =
          position?.id &&
          liveGridApi(api, featuredApi)?.getRowNode(position.id);
        const pixel =
          row?.rowTop != null && row.rowIndex != null
            ? row.rowTop + position.offset
            : position?.top ?? 0;
        viewport.scrollTop = clamp(
          pixel,
          viewport.scrollHeight,
          viewport.clientHeight,
        );
        const horizontal = last(root.current, ".ag-center-cols-viewport");
        if (horizontal && position) horizontal.scrollLeft = position.left;
      },
      focus(id) {
        if (!id) return false;
        const marker = Array.from(
          root.current?.querySelectorAll("[data-catalog-app]") ?? [],
        ).find((element) => element.dataset.catalogApp === id);
        const target =
          narrow || isCards ? marker : marker?.closest('[col-id="app"]');
        const clip =
          narrow || isCards
            ? root.current?.closest("main")
            : target?.closest(".ag-body-viewport");
        if (!target || !isInViewport(target, clip)) return false;
        target.focus({ preventScroll: true });
        return document.activeElement === target;
      },
    }),
    [api, dismiss, featuredApi, isCards, narrow, root],
  );
}

export default function IntegrationsGrid({
  apps,
  loading = false,
  canConnect = false,
  canCustomServer = canConnect,
  connectorsOff = false,
  switchState = connectorsOff ? "off" : "on",
  unsignedApps,
  removalHeld,
  featured = false,
  search = "",
  navigationRef,
  drawerOpen = false,
  onOpen,
  onOpenUsage,
  onQuickConnect,
  onTryTool,
  connectingAppId = null,
  recentlyConnectedIds,
  readinessByApp,
  tierShared = false,
  layout = "list",
  readyLabel = false,
  preserveOrder = false,
}) {
  const theme = useTheme();
  const narrow = useMediaQuery(theme.breakpoints.down("sm"));
  const isCards = !narrow && layout === "grid";
  const stateKey = narrow || isCards ? undefined : STATE_KEY;
  const query = search.trim();
  const api = useRef(null);
  const featuredApi = useRef(null);
  const [visibleCards, setVisibleCards] = useState(CARD_PAGE_SIZE);

  useEffect(() => {
    setVisibleCards(CARD_PAGE_SIZE);
  }, [apps.length, query, layout]);

  const [sorted, setSorted] = useState(() => {
    migrateColumnState(PREVIOUS_STATE_KEY, STATE_KEY, carriedLayout);
    return Boolean(loadColumnState(stateKey)?.some((column) => column?.sort));
  });
  const relevance = useRelevanceOrder(api, Boolean(query), stateKey, setSorted);
  const root = useRef(null);
  const tooltip = useCatalogTooltip(drawerOpen);
  useGridReturn(
    navigationRef,
    root,
    api,
    featuredApi,
    narrow,
    isCards,
    tooltip.dismiss,
  );

  const [moreBelow, setMoreBelow] = useState(false);
  const track = useCallback((event) => setMoreBelow(trackEnd(event.api)), []);
  const rows = useMemo(() => {
    const mapped = apps.map((app) => {
      const match = query && searchMatch(app, query)?.reason;
      const reason =
        query.toLowerCase() === "mail" && app.id === "agentmail"
          ? "Matches name: Mail"
          : match?.startsWith("Matches id:")
            ? "Matches app identifier"
            : match === "Matches category: Crm"
              ? "Matches category: CRM"
              : match;
      const readiness = readinessByApp?.get(app.id);
      const hasUnsignedStart = unsignedApps?.has(app.id);
      const hasRemovalHold = removalHeld?.has(app.id);
      const recentlyConnected = Boolean(recentlyConnectedIds?.has(app.id));
      return reason ||
        readiness ||
        hasRemovalHold ||
        tierShared ||
        recentlyConnected
        ? {
            ...app,
            ...(reason && { [MATCH_REASON]: reason }),
            readiness,
            hasUnsignedStart,
            removalHeld: hasRemovalHold,
            recentlyConnected,
            tierShared,
          }
        : app;
    });
    if (!query && !preserveOrder) mapped.sort(appOrder);
    return mapped.every((row, index) => row === apps[index]) ? apps : mapped;
  }, [
    apps,
    query,
    preserveOrder,
    readinessByApp,
    recentlyConnectedIds,
    removalHeld,
    unsignedApps,
    tierShared,
  ]);
  const featuredRows =
    featured && !query && !sorted
      ? FEATURED_APPS.map((id) =>
          rows.find(
            (row) =>
              row.id === id &&
              !isHeld(row) &&
              !row.removalHeld &&
              !row.servers?.length &&
              row.providers?.length &&
              !row.providers.some(
                (provider) => provider.connect?.configured === true,
              ),
          ),
        ).filter(Boolean)
      : [];
  const featuredIds = new Set(featuredRows.map(({ id }) => id));
  const remainingRows = featuredRows.length
    ? rows.filter(({ id }) => !featuredIds.has(id))
    : rows;

  const actions = useMemo(
    () => ({
      canConnect,
      canCustomServer,
      switchState,
      narrow,
      readyLabel,
    }),
    [canConnect, canCustomServer, switchState, narrow, readyLabel],
  );
  const openCurrent = useRef(onOpen);
  openCurrent.current = onOpen;
  const openApp = useCallback((app) => openCurrent.current(app), []);
  const quickConnectCurrent = useRef(onQuickConnect);
  quickConnectCurrent.current = onQuickConnect;
  const triggerQuickConnect = useCallback(
    (app) => quickConnectCurrent.current?.(app),
    [],
  );
  const hasQuickConnect = Boolean(onQuickConnect);
  const columnDefs = useMemo(
    () =>
      desktopColumns(
        actions,
        openApp,
        hasQuickConnect ? triggerQuickConnect : undefined,
      ),
    [actions, openApp, hasQuickConnect, triggerQuickConnect],
  );
  const openRow = useCallback(({ data }) => openApp(data), [openApp]);
  const rowId = useCallback(({ data }) => data.id, []);
  const gridProps = {
    loading,
    columnDefs,
    defaultColDef: query ? SEARCH_COLUMNS : BROWSE_COLUMNS,
    getRowId: rowId,
    rowHeight: ROW_HEIGHT.twoLine,
    onRowClicked: openRow,
    rowStyle: ROW_STYLE,
    tooltipShowMode: "whenTruncated",
    suppressNoRowsOverlay: true,
    ensureDomOrder: true,
    animateRows: false,
  };

  if (narrow) {
    const shownNarrow = remainingRows.slice(0, visibleCards);
    const remainingNarrowCount = remainingRows.length - shownNarrow.length;
    const row = (data) => (
      <NarrowAppRow
        key={data.id}
        data={data}
        onOpen={openApp}
        canCustomServer={canCustomServer}
        action={rowAction(data, actions)}
      />
    );
    const heading = (key, label) => (
      <Box component="li" role="presentation" key={key} sx={{ px: 1, pt: 1 }}>
        <Typography component="h2" typography="s1">
          {label}
        </Typography>
      </Box>
    );
    return (
      <Box
        component="ul"
        ref={root}
        role="list"
        aria-label="Apps"
        data-testid="integrations-grid"
        sx={{ p: 0, m: 0, pb: 2, width: "100%", listStyle: "none" }}
      >
        {featuredRows.length > 0 && [
          heading("featured", "Featured apps"),
          ...featuredRows.map(row),
          remainingRows.length > 0 && heading("other", "All other apps"),
        ]}
        {shownNarrow.map(row)}
        {remainingNarrowCount > 0 && (
          <Box
            component="li"
            role="presentation"
            sx={{ display: "flex", justifyContent: "center", pt: 1.5 }}
          >
            <Button
              variant="outlined"
              color="inherit"
              size="small"
              onClick={() => setVisibleCards((count) => count + CARD_PAGE_SIZE)}
              sx={{ borderColor: "border.control" }}
            >
              Load more connectors ({remainingNarrowCount.toLocaleString()}{" "}
              remaining)
            </Button>
          </Box>
        )}
      </Box>
    );
  }

  if (isCards) {
    const shownRemaining = remainingRows.slice(0, visibleCards);
    const remainingCount = remainingRows.length - shownRemaining.length;
    const renderCards = (items) => (
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: {
            xs: "1fr",
            sm: "repeat(2, minmax(0, 1fr))",
            xl: "repeat(3, minmax(0, 1fr))",
          },
          gap: 1.5,
          alignItems: "stretch",
        }}
      >
        {items.map((data) => (
          <ConnectorCard
            key={data.id}
            data={data}
            action={rowAction(data, actions)}
            canCustomServer={canCustomServer}
            onOpen={openApp}
            onOpenUsage={onOpenUsage}
            onQuickConnect={onQuickConnect}
            onTryTool={onTryTool}
            connecting={connectingAppId === data.id}
            readyLabel={readyLabel}
          />
        ))}
      </Box>
    );

    return (
      <Box
        ref={root}
        data-testid="integrations-grid"
        data-layout="grid"
        sx={{
          display: "flex",
          flexDirection: "column",
          gap: 2,
          width: "100%",
          minWidth: 0,
          pb: 10,
        }}
      >
        {featuredRows.length > 0 && (
          <>
            <Typography
              component="h2"
              typography="s1"
              fontWeight="fontWeightMedium"
            >
              Featured apps
            </Typography>
            {renderCards(featuredRows)}
            {remainingRows.length > 0 && (
              <Typography
                component="h2"
                typography="s1"
                fontWeight="fontWeightMedium"
                sx={{ mt: 1 }}
              >
                All other apps
              </Typography>
            )}
          </>
        )}
        {shownRemaining.length > 0 && renderCards(shownRemaining)}
        {remainingCount > 0 && (
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              gap: 1.5,
              pt: 1,
            }}
          >
            <Button
              variant="outlined"
              color="inherit"
              size="small"
              onClick={() => setVisibleCards((count) => count + CARD_PAGE_SIZE)}
              sx={{ borderColor: "border.control" }}
            >
              Load more connectors ({remainingCount.toLocaleString()} remaining)
            </Button>
            {remainingCount <= 200 ? (
              <Button
                variant="outlined"
                size="small"
                onClick={() => setVisibleCards(remainingRows.length)}
              >
                Show all {remainingRows.length.toLocaleString()}
              </Button>
            ) : (
              <Button
                variant="outlined"
                size="small"
                onClick={() => setVisibleCards((count) => count + 200)}
              >
                Load next 200
              </Button>
            )}
          </Box>
        )}
      </Box>
    );
  }

  return (
    <Box
      ref={root}
      {...tooltip.events}
      data-testid="integrations-grid"
      data-layout="list"
      sx={{
        flex: "1 1 0",
        // At least nine rows and the header, even under the page's strips
        // and filters: the page scrolls rather than the table shrinking to
        // four rows over empty space.
        minHeight: 560,
        position: "relative",
        width: "100%",
        display: "flex",
        flexDirection: "column",
        gap: 0.75,
        "& .ag-cell-focus": ROW_FOCUS,
        "& .ag-row:has([col-id=app]:focus)": ROW_FOCUS,
      }}
    >
      {featuredRows.length > 0 && (
        <>
          <Typography component="h2" typography="s1">
            Featured apps
          </Typography>
          <GatewayGrid
            {...gridProps}
            rowData={featuredRows}
            defaultColDef={
              remainingRows.length ? SEARCH_COLUMNS : BROWSE_COLUMNS
            }
            height="auto"
            domLayout="autoHeight"
            onGridReady={(event) => {
              featuredApi.current = event.api;
            }}
            onSortChanged={(event) => {
              if (!remainingRows.length) relevance.onSortChanged(event);
            }}
          />
          {remainingRows.length > 0 && (
            <Typography component="h2" typography="s1">
              All other apps
            </Typography>
          )}
        </>
      )}
      {(remainingRows.length > 0 || loading) && (
        <GatewayGrid
          {...gridProps}
          rowData={loading ? undefined : remainingRows}
          {...relevance}
          onBodyScroll={track}
          onFirstDataRendered={track}
          onGridSizeChanged={track}
          onModelUpdated={track}
        />
      )}
      <Popper
        open={Boolean(tooltip.popup)}
        anchorEl={tooltip.popup?.anchor}
        placement="top"
        role="tooltip"
        sx={(activeTheme) => ({
          zIndex: activeTheme.zIndex.tooltip,
          pointerEvents: "none",
        })}
      >
        <Box
          sx={(activeTheme) => ({
            typography: "s2",
            maxWidth: 280,
            bgcolor: "background.overlay",
            color: "text.primary",
            border: "1px solid",
            borderColor: "divider",
            boxShadow: activeTheme.customShadows?.dropdown,
            borderRadius: 1,
            px: 1,
            py: 0.5,
          })}
        >
          {tooltip.popup?.label}
        </Box>
      </Popper>
      {remainingRows.length > 0 && moreBelow && (
        <Typography typography="s2" color="text.secondary" sx={{ pt: 0.75 }}>
          More apps below
        </Typography>
      )}
    </Box>
  );
}

IntegrationsGrid.propTypes = {
  readinessByApp: PropTypes.instanceOf(Map),
  tierShared: PropTypes.bool,
  apps: PropTypes.array.isRequired,
  loading: PropTypes.bool,
  canConnect: PropTypes.bool,
  canCustomServer: PropTypes.bool,
  connectorsOff: PropTypes.bool,
  switchState: PropTypes.string,
  unsignedApps: PropTypes.instanceOf(Set),
  removalHeld: PropTypes.instanceOf(Set),
  featured: PropTypes.bool,
  search: PropTypes.string,
  navigationRef: PropTypes.object,
  drawerOpen: PropTypes.bool,
  onOpen: PropTypes.func.isRequired,
  onOpenUsage: PropTypes.func,
  onQuickConnect: PropTypes.func,
  onTryTool: PropTypes.func,
  connectingAppId: PropTypes.string,
  recentlyConnectedIds: PropTypes.instanceOf(Set),
  layout: PropTypes.oneOf(["grid", "list"]),
  readyLabel: PropTypes.bool,
  preserveOrder: PropTypes.bool,
};
