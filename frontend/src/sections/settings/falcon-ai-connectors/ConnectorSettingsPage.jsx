import EmptyState from "src/components/empty-state";
import { HOST_API } from "src/config-global";
import React, { useState, useEffect, useCallback } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import { LoadingScreen } from "src/components/loading-screen";
import ErrorState from "src/components/error-state";
import Alert from "@mui/material/Alert";
import TextField from "@mui/material/TextField";
import InputAdornment from "@mui/material/InputAdornment";
import ListItemButton from "@mui/material/ListItemButton";
import ListItemIcon from "@mui/material/ListItemIcon";
import ListItemText from "@mui/material/ListItemText";
import Switch from "@mui/material/Switch";
import CircularProgress from "@mui/material/CircularProgress";
import Divider from "@mui/material/Divider";
import MenuItem from "@mui/material/MenuItem";
import Select from "@mui/material/Select";
import FormControl from "@mui/material/FormControl";
import { alpha, useTheme } from "@mui/material/styles";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import ToolsSkeleton from "src/sections/falcon-ai/components/ToolsSkeleton";
import {
  LAST_ENABLED_TOOL_HINT,
  isOnlyEnabledTool,
  toolActionErrorMessage,
} from "src/sections/falcon-ai/components/connectorTools";
import { useConnectorToolPermissions } from "src/sections/falcon-ai/hooks/useConnectorToolPermissions";
import { useOAuthPopup } from "src/sections/falcon-ai/hooks/useOAuthPopup";
import OAuthSignInNotice from "src/sections/falcon-ai/components/OAuthSignInNotice";
import OAuthSignInError from "src/sections/falcon-ai/components/OAuthSignInError";
import { useQueryClient } from "@tanstack/react-query";
import {
  falconAIQueryKeys,
  fetchConnectors,
  getConnector,
  useConnector,
  createConnector,
  updateConnector,
  deleteConnector,
  testConnector,
  discoverConnectorTools,
  authenticateConnector,
} from "src/sections/falcon-ai/hooks/useFalconAPI";
import { safeOAuthAuthorizationUrl } from "src/utils/oauth-redirect";
import { buildConnectorSavePayload } from "./utils";

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------
function getConnectorIcon(connector) {
  const name = (connector.name || "").toLowerCase();
  if (name.includes("github")) return "mdi:github";
  if (name.includes("gitlab")) return "mdi:gitlab";
  if (name.includes("jira")) return "mdi:jira";
  if (name.includes("slack")) return "mdi:slack";
  if (name.includes("notion")) return "simple-icons:notion";
  if (name.includes("linear")) return "solar:kanban-linear";
  if (name.includes("sentry")) return "solar:bug-linear";
  if (name.includes("postgres")) return "solar:database-linear";
  return "solar:widget-linear";
}

function getStatusInfo(connector) {
  const isVerified = connector.is_verified;
  const isActive = connector.is_active ?? true;
  if (!isActive) return { label: "Inactive", color: "default" };
  if (isVerified) return { label: "Connected", color: "success" };
  return { label: "Pending", color: "warning" };
}

// ---------------------------------------------------------------------------
// Main Page
// ---------------------------------------------------------------------------
export default function ConnectorSettingsPage() {
  const theme = useTheme();
  const queryClient = useQueryClient();
  const [connectors, setConnectors] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  // True when the list loaded but one of its sources failed, so rows may be
  // missing. Kept apart from `error`: a partial list is not a failed load.
  const [partial, setPartial] = useState(false);
  const [search, setSearch] = useState("");
  const [selectedId, setSelectedId] = useState(null);
  const [isEditing, setIsEditing] = useState(false);
  const [isNew, setIsNew] = useState(false);
  const {
    data: selectedConnector,
    refetch: refetchSelectedConnector,
    isLoading: isConnectorLoading,
  } = useConnector(selectedId, {
    enabled: Boolean(selectedId) && !isNew,
  });

  const loadConnectors = useCallback(async ({ showSpinner = true } = {}) => {
    try {
      if (showSpinner) {
        setLoading(true);
      }
      const data = await fetchConnectors();
      const results = data.results || data || [];
      setConnectors(Array.isArray(results) ? results : []);
      setPartial(data?.partial === true);
      setError(null);
    } catch {
      setPartial(false);
      setError("Failed to load connectors.");
    } finally {
      if (showSpinner) {
        setLoading(false);
      }
    }
  }, []);

  const refreshSelected = useCallback(
    async (id) => {
      if (!id) {
        await loadConnectors({ showSpinner: false });
        return;
      }
      try {
        if (id === selectedId) {
          const { data: detail } = await refetchSelectedConnector();
          if (detail?.id) {
            setConnectors((prev) =>
              prev.map((c) => (c.id === detail.id ? { ...c, ...detail } : c)),
            );
            return;
          }
        }
        await loadConnectors({ showSpinner: false });
      } catch {
        await loadConnectors({ showSpinner: false });
      }
    },
    [loadConnectors, refetchSelectedConnector, selectedId],
  );

  // Sign-in failures to show on a connector, keyed by connector id: an error
  // callback from its popup. Held here so they follow the connector the popup
  // was opened for and survive a reload whose record carries no last_error.
  // Each is { message, serverMessage }: the app's own sentence and the text the
  // callback page reported, which is shown apart from it under its own label.
  const [signInErrors, setSignInErrors] = useState({});
  const setSignInError = useCallback((connectorId, message, serverMessage) => {
    setSignInErrors((prev) => {
      if (message) {
        return { ...prev, [connectorId]: { message, serverMessage } };
      }
      if (!(connectorId in prev)) return prev;
      const next = { ...prev };
      delete next[connectorId];
      return next;
    });
  }, []);

  // Reloads one connector's list row and detail record.
  const reloadConnector = useCallback(
    (connectorId) => {
      queryClient.invalidateQueries({
        queryKey: falconAIQueryKeys.connector(connectorId),
      });
      return loadConnectors({ showSpinner: false });
    },
    [queryClient, loadConnectors],
  );

  const handleOAuthCallback = useCallback(
    async ({ connectorId, status, message }) => {
      // Every callback arrives here through the hook, which has already
      // checked that it came from the popup this page opened.
      if (connectorId == null) return;
      if (status === "success") {
        setSignInError(connectorId, null);
        // The backend discovers tools during the callback; this covers a race
        // where that had not finished.
        try {
          await discoverConnectorTools(connectorId);
        } catch {
          /* */
        }
        if (connectorId === selectedId) {
          await refreshSelected(connectorId);
        } else {
          await reloadConnector(connectorId);
        }
        return;
      }
      if (status !== "error") return;
      // The app's own sentence, with the callback's text kept apart from it:
      // that text can be the sign-in server's own words. The hook passes it
      // only for an attempt that is still pending.
      setSignInError(
        connectorId,
        "Sign-in did not complete.",
        typeof message === "string" && message.trim() ? message : undefined,
      );
      // No tool discovery: nothing was authorised.
      reloadConnector(connectorId);
    },
    [reloadConnector, refreshSelected, selectedId, setSignInError],
  );

  // Asked by the popup hook when the popup reads as closed with no callback:
  // the callback page may have signed the connector in without reaching us.
  // When it did not, the connector is reloaded, as its record may carry the
  // reason (a failed token exchange is stored as last_error); a success
  // reloads through the callback path instead.
  const isConnectorSignedIn = useCallback(
    async (connectorId) => {
      const detail = await getConnector(connectorId);
      if (detail?.is_verified && !detail?.last_error) return true;
      reloadConnector(connectorId);
      return false;
    },
    [reloadConnector],
  );

  const {
    notice: signInNotice,
    startSignIn,
    continueSignIn,
    cancelPendingSignIn,
  } = useOAuthPopup({
    onCallback: handleOAuthCallback,
    isSignedIn: isConnectorSignedIn,
  });

  useEffect(() => {
    loadConnectors();
  }, [loadConnectors]);

  const selectedFromList = connectors.find((c) => c.id === selectedId) || null;
  const selected =
    selectedConnector?.id != null &&
    String(selectedConnector.id) === String(selectedId)
      ? { ...(selectedFromList || {}), ...selectedConnector }
      : selectedFromList;
  const filtered = connectors.filter(
    (c) => !search || c.name?.toLowerCase().includes(search.toLowerCase()),
  );

  const handleSelect = (id) => {
    setSelectedId(id);
    setIsEditing(false);
    setIsNew(false);
  };

  const handleNew = () => {
    setSelectedId(null);
    setIsNew(true);
    setIsEditing(true);
  };

  const handleSaved = async () => {
    await loadConnectors();
    if (selectedId && !isNew) {
      await refetchSelectedConnector();
    }
    setIsEditing(false);
    setIsNew(false);
  };

  const handleDelete = async (id) => {
    try {
      await deleteConnector(id);
      setConnectors((prev) => prev.filter((c) => c.id !== id));
      if (selectedId === id) {
        setSelectedId(null);
        setIsEditing(false);
      }
    } catch {
      /* */
    }
  };

  const retryLoad = () => loadConnectors();

  if (loading) {
    return <LoadingScreen sx={{ height: "100%", minHeight: "60vh" }} />;
  }

  return (
    <Box>
      {/* Header */}
      <Box
        mb={3}
        display="flex"
        alignItems="flex-start"
        justifyContent="space-between"
      >
        <Box>
          <Typography
            sx={{
              typography: "m2",
              fontWeight: "fontWeightSemiBold",
              color: "text.primary",
            }}
          >
            Connectors
          </Typography>
          <Typography
            sx={{
              typography: "s1",
              fontWeight: "fontWeightRegular",
              color: "text.secondary",
              mt: 0.5,
            }}
          >
            Connect external MCP servers to give Chat additional tools and
            capabilities.
          </Typography>
        </Box>
        <Button
          type="button"
          variant="contained"
          startIcon={<Iconify icon="solar:add-linear" width={18} />}
          onClick={handleNew}
          sx={{ flexShrink: 0 }}
        >
          Add Connector
        </Button>
      </Box>

      {error && (
        <Alert
          severity="error"
          sx={{ mb: 2 }}
          action={
            <Button color="inherit" size="small" onClick={retryLoad}>
              Retry
            </Button>
          }
        >
          {error}
        </Alert>
      )}
      {!error && partial && (
        <Alert
          severity="warning"
          sx={{ mb: 2 }}
          action={
            <Button color="inherit" size="small" onClick={retryLoad}>
              Retry
            </Button>
          }
        >
          Some connectors could not be loaded, so this list may be incomplete.
        </Alert>
      )}

      {/* 2-column layout */}
      <Box
        sx={{
          display: "flex",
          border: "1px solid",
          borderColor: "border.default",
          borderRadius: "8px",
          overflow: "hidden",
          minHeight: 500,
          bgcolor: "background.paper",
        }}
      >
        {/* Left: Connector list */}
        <Box
          sx={{
            width: 280,
            flexShrink: 0,
            borderRight: "1px solid",
            borderColor: "border.default",
            display: "flex",
            flexDirection: "column",
          }}
        >
          {/* Search */}
          <Box sx={{ p: 1.5 }}>
            <TextField
              size="small"
              fullWidth
              placeholder="Search connectors..."
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              InputProps={{
                startAdornment: (
                  <InputAdornment position="start">
                    <Iconify
                      icon="solar:magnifier-linear"
                      width={14}
                      sx={{ color: "text.disabled" }}
                    />
                  </InputAdornment>
                ),
              }}
              sx={{
                "& .MuiInputBase-root": {
                  fontSize: 11,
                  height: 34,
                  borderRadius: "8px",
                },
              }}
            />
          </Box>

          {/* List */}
          <Box sx={{ flex: 1, overflow: "auto", px: 0.75 }}>
            {filtered.length === 0 && !loading && (
              <Typography
                sx={{
                  textAlign: "center",
                  py: 4,
                  color: "text.disabled",
                  fontSize: 11,
                }}
              >
                {search
                  ? "No matching connectors"
                  : error
                    ? "Connectors could not be loaded"
                    : partial
                      ? "Some connectors could not be loaded"
                      : "No connectors yet"}
              </Typography>
            )}
            {filtered.map((conn) => {
              const statusInfo = getStatusInfo(conn);
              const isActive = conn.id === selectedId && !isNew;
              return (
                <ListItemButton
                  key={conn.id}
                  selected={isActive}
                  onClick={() => handleSelect(conn.id)}
                  sx={{
                    borderRadius: "6px",
                    mb: "2px",
                    px: 1.5,
                    py: 0,
                    height: 28,
                    minHeight: 0,
                    "&.Mui-selected": {
                      bgcolor: theme.palette.action.selected,
                    },
                    "&:hover": { bgcolor: theme.palette.action.hover },
                  }}
                >
                  <ListItemIcon sx={{ minWidth: 28, color: "text.secondary" }}>
                    <Iconify icon={getConnectorIcon(conn)} width={14} />
                  </ListItemIcon>
                  <ListItemText
                    primary={conn.name}
                    primaryTypographyProps={{
                      noWrap: true,
                      fontSize: 11,
                      fontWeight: isActive ? 500 : 400,
                    }}
                  />
                  <Typography
                    component="span"
                    sx={{ ml: 0.5, fontSize: 11, color: "text.tertiary" }}
                  >
                    {statusInfo.label}
                  </Typography>
                </ListItemButton>
              );
            })}
          </Box>
        </Box>

        {/* Right: Detail / Edit / Empty */}
        <Box
          sx={{
            flex: 1,
            display: "flex",
            flexDirection: "column",
            overflow: "auto",
          }}
        >
          {isEditing ? (
            <ConnectorEditor
              connector={isNew ? null : selected}
              onSaved={handleSaved}
              onCancel={() => {
                setIsEditing(false);
                setIsNew(false);
              }}
            />
          ) : selected ? (
            <ConnectorDetail
              connector={selected}
              loading={isConnectorLoading}
              onEdit={() => setIsEditing(true)}
              onDelete={() => handleDelete(selected.id)}
              onRefresh={() => refreshSelected(selected.id)}
              signInNotice={signInNotice}
              onStartSignIn={startSignIn}
              onContinueSignIn={continueSignIn}
              onCancelSignIn={cancelPendingSignIn}
              signInError={signInErrors[selected.id]}
              onSignInError={setSignInError}
            />
          ) : connectors.length === 0 && (error || partial) ? (
            // A failed or partial load is not an empty account: offering
            // "Add connector" here would hide connectors the user already has.
            <ErrorState
              title={
                error
                  ? "Couldn't load connectors"
                  : "Some connectors couldn't be loaded"
              }
              detail={
                error
                  ? "The connector list did not load. Your connectors are not shown until it does."
                  : "Part of the connector list did not load, so connectors you added may be missing."
              }
              onRetry={retryLoad}
              sx={{ pt: 6, pb: 6, justifyContent: "center" }}
            />
          ) : (
            <EmptyState
              icon="solar:widget-linear"
              title={
                connectors.length === 0
                  ? "No connectors yet"
                  : "Select a connector"
              }
              description={
                connectors.length === 0
                  ? "Add an external MCP server to give Chat access to additional tools."
                  : "Choose a connector from the list to view its details and tools."
              }
              action={
                connectors.length === 0 ? (
                  <Button
                    type="button"
                    variant="contained"
                    color="primary"
                    size="small"
                    onClick={handleNew}
                  >
                    Add connector
                  </Button>
                ) : undefined
              }
              sx={{ pt: 6, pb: 6, justifyContent: "center" }}
            />
          )}
        </Box>
      </Box>
    </Box>
  );
}

// ---------------------------------------------------------------------------
// Connector Detail (read-only)
// ---------------------------------------------------------------------------
function ConnectorDetail({
  connector,
  loading,
  onEdit,
  onDelete,
  onRefresh,
  signInNotice,
  onStartSignIn,
  onContinueSignIn,
  onCancelSignIn,
  signInError,
  onSignInError,
}) {
  const theme = useTheme();
  const statusInfo = getStatusInfo(connector);
  const [testing, setTesting] = useState(false);
  const [discovering, setDiscovering] = useState(false);
  const [reauthing, setReauthing] = useState(false);
  const [feedback, setFeedback] = useState(null);
  // Ordering, the last-tool guard, optimistic display and rollback are shared
  // with the Customize pane. The switch reads through the react-query cache
  // this writes to, so no local copy of the record is needed here.
  const {
    toolError,
    pendingNames,
    handleToolToggle: toggleTool,
  } = useConnectorToolPermissions({
    connector,
    onApply: () => {},
    onDrained: onRefresh,
  });

  const tools = connector.discovered_tools || [];
  const enabledTools = connector.enabled_tool_names || [];

  useEffect(() => {
    setFeedback(null);
  }, [connector.id]);

  const isToolEnabled = (toolName) => {
    if (enabledTools.length === 0 && tools.length > 0) return true; // all enabled by default
    return enabledTools.includes(toolName);
  };

  const handleTest = async () => {
    setFeedback(null);
    setTesting(true);
    try {
      const result = await testConnector(connector.id);
      if (result?.status === false || result?.result?.success === false) {
        setFeedback({
          severity: "error",
          message:
            result?.error || result?.result?.error || "Connection test failed.",
        });
      } else {
        setFeedback({
          severity: "success",
          message:
            result?.message || result?.detail || "Connection test succeeded.",
        });
      }
      await onRefresh();
    } catch (error) {
      setFeedback({
        severity: "error",
        message: toolActionErrorMessage(error, "Connection test failed."),
      });
    } finally {
      setTesting(false);
    }
  };

  const handleDiscover = async () => {
    setFeedback(null);
    setDiscovering(true);
    try {
      const result = await discoverConnectorTools(connector.id);
      if (result?.status === false) {
        setFeedback({
          severity: "error",
          message: result?.error || "Tool discovery failed.",
        });
      } else {
        const discoveredCount =
          result?.discovered_count ??
          (Array.isArray(result?.result?.discovered_tools)
            ? result.result.discovered_tools.length
            : null);
        setFeedback({
          severity: "success",
          message:
            discoveredCount == null
              ? "Tool discovery completed."
              : `Discovered ${discoveredCount} tool${discoveredCount === 1 ? "" : "s"}.`,
        });
      }
      await onRefresh();
    } catch (error) {
      setFeedback({
        severity: "error",
        message: toolActionErrorMessage(error, "Tool discovery failed."),
      });
    } finally {
      setDiscovering(false);
    }
  };

  const handleReauth = async () => {
    onCancelSignIn?.();
    setFeedback(null);
    onSignInError?.(connector.id, null);
    const alreadyConnected = Boolean(
      connector?.is_verified && !connector?.last_error,
    );
    setReauthing(true);
    try {
      const result = await authenticateConnector(connector.id);
      const authUrl =
        result?.authorizationUrl ||
        result?.authorization_url ||
        result?.auth_url ||
        result?.oauth_url ||
        result?.result?.authorizationUrl ||
        result?.result?.authorization_url;
      // Only an https authorization page is opened.
      const safeAuthUrl = safeOAuthAuthorizationUrl(authUrl);
      if (safeAuthUrl) {
        // A blocked popup becomes a notice whose Continue button reuses this
        // url; one that closes without reporting back offers a new sign-in.
        onStartSignIn(connector.id, safeAuthUrl.href, { alreadyConnected });
      } else if (authUrl) {
        setFeedback({
          severity: "error",
          message: "The connector's sign-in address is not allowed.",
        });
      } else {
        if (!result?.result?.discovery_warning) {
          setFeedback({
            severity: result?.status === false ? "error" : "success",
            message:
              result?.message || result?.detail || "Authentication updated.",
          });
        }
        await onRefresh();
      }
    } catch (error) {
      setFeedback({
        severity: "error",
        message: toolActionErrorMessage(error, "Authentication failed."),
      });
    } finally {
      setReauthing(false);
    }
  };

  const handleToolToggle = (toolName) => toggleTool(connector.id, toolName);

  return (
    <Box
      sx={{
        flex: 1,
        display: "flex",
        flexDirection: "column",
        overflow: "auto",
        p: 3,
      }}
    >
      {/* Header */}
      <Box
        sx={{
          display: "flex",
          alignItems: "flex-start",
          justifyContent: "space-between",
          mb: 2.5,
        }}
      >
        <Box sx={{ display: "flex", alignItems: "center", gap: 1.5 }}>
          <Box
            sx={{
              width: 40,
              height: 40,
              borderRadius: "8px",
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              bgcolor: alpha(theme.palette.primary.main, 0.1),
              color: "primary.main",
            }}
          >
            <Iconify icon={getConnectorIcon(connector)} width={18} />
          </Box>
          <Box>
            <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
              <Typography sx={{ fontSize: 14, fontWeight: 600 }}>
                {connector.name}
              </Typography>
              <Chip
                label={statusInfo.label}
                size="small"
                variant="outlined"
                color={statusInfo.color}
              />
            </Box>
            {connector.description && (
              <Typography
                sx={{ fontSize: 11, color: "text.secondary", mt: 0.25 }}
              >
                {connector.description}
              </Typography>
            )}
          </Box>
        </Box>
      </Box>

      {/* Metadata */}
      <Box
        sx={{
          p: 2,
          borderRadius: "8px",
          mb: 2,
          bgcolor: "background.neutral",
          border: (t) => `1px solid ${t.palette.divider}`,
        }}
      >
        <Box sx={{ display: "flex", gap: 4, flexWrap: "wrap" }}>
          <Box>
            <Typography
              sx={{
                fontSize: 11,
                fontWeight: 600,
                color: "text.disabled",
                mb: 0.25,
              }}
            >
              Server URL
            </Typography>
            <Typography sx={{ fontSize: 11, fontFamily: "monospace" }}>
              {connector.server_url}
            </Typography>
          </Box>
          <Box>
            <Typography
              sx={{
                fontSize: 11,
                fontWeight: 600,
                color: "text.disabled",
                mb: 0.25,
              }}
            >
              Authentication
            </Typography>
            <Typography sx={{ fontSize: 11 }}>
              {connector.auth_type || "none"}
            </Typography>
          </Box>
          <Box>
            <Typography
              sx={{
                fontSize: 11,
                fontWeight: 600,
                color: "text.disabled",
                mb: 0.25,
              }}
            >
              Transport
            </Typography>
            <Typography sx={{ fontSize: 11 }}>
              {connector.transport || "sse"}
            </Typography>
          </Box>
        </Box>
      </Box>

      {/* Error */}
      {connector.discovery_warning && (
        <Alert severity="warning" sx={{ mb: 2 }}>
          {connector.discovery_warning}
        </Alert>
      )}
      {connector.last_error && (
        <Alert severity="error" sx={{ mb: 2 }}>
          {connector.last_error}
        </Alert>
      )}

      {feedback && feedback.message !== connector.last_error && (
        <Alert severity={feedback.severity} sx={{ mb: 2 }}>
          {feedback.message}
        </Alert>
      )}

      {signInNotice && signInNotice.connectorId === connector.id && (
        <OAuthSignInNotice
          notice={signInNotice}
          onContinue={onContinueSignIn}
          onSignInAgain={reauthing ? undefined : handleReauth}
        />
      )}

      <OAuthSignInError
        error={signInError}
        storedError={connector.last_error}
      />

      {toolError && (
        <Alert severity="warning" sx={{ mb: 2 }}>
          {toolError}
        </Alert>
      )}

      {/* Actions */}
      <Box sx={{ display: "flex", gap: 1, mb: 3, flexWrap: "wrap" }}>
        <Button
          type="button"
          size="small"
          variant="outlined"
          startIcon={<Iconify icon="solar:pen-linear" width={13} />}
          onClick={onEdit}
        >
          Edit
        </Button>
        {connector.auth_type === "oauth" && (
          <Button
            type="button"
            size="small"
            variant="outlined"
            startIcon={<Iconify icon="solar:refresh-linear" width={13} />}
            onClick={handleReauth}
            disabled={reauthing}
          >
            {reauthing ? "Authenticating..." : "Re-authenticate"}
          </Button>
        )}
        <Button
          type="button"
          size="small"
          variant="outlined"
          startIcon={<Iconify icon="solar:magnifier-linear" width={13} />}
          onClick={handleDiscover}
          disabled={discovering}
        >
          {discovering ? "Discovering..." : "Discover Tools"}
        </Button>
        <Button
          type="button"
          size="small"
          variant="outlined"
          startIcon={<Iconify icon="solar:plug-circle-linear" width={13} />}
          onClick={handleTest}
          disabled={testing}
        >
          {testing ? "Testing..." : "Test Connection"}
        </Button>
        <Button
          type="button"
          size="small"
          variant="outlined"
          color="error"
          startIcon={<Iconify icon="solar:trash-bin-trash-linear" width={13} />}
          onClick={onDelete}
          sx={{
            ml: "auto",
          }}
        >
          Delete
        </Button>
      </Box>

      {/* Tools */}
      <Divider sx={{ mb: 2 }} />
      <Typography sx={{ fontSize: 11, fontWeight: 600, mb: 1.5 }}>
        Discovered Tools{" "}
        {tools.length > 0 && (
          <Chip
            label={tools.length}
            size="small"
            variant="outlined"
            sx={{ ml: 0.5 }}
          />
        )}
      </Typography>

      {loading ? (
        <ToolsSkeleton
          title={null}
          subtitle={null}
          groupHeader={false}
          trailing="switch"
        />
      ) : tools.length === 0 ? (
        <EmptyState
          icon="solar:toolbox-linear"
          title="No tools yet"
          description="Click Discover Tools or Re-authenticate to fetch available tools."
          sx={{ pt: 6, pb: 6 }}
        />
      ) : (
        <Box
          sx={{
            borderRadius: "8px",
            border: (t) => `1px solid ${t.palette.divider}`,
            overflow: "hidden",
          }}
        >
          {tools.map((tool, i) => {
            const name = typeof tool === "string" ? tool : tool.name;
            const desc = typeof tool === "string" ? "" : tool.description;
            const enabled = isToolEnabled(name);
            return (
              <Box
                key={name}
                sx={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  px: 2,
                  py: 1,
                  borderTop:
                    i > 0 ? (t) => `1px solid ${t.palette.divider}` : "none",
                  "&:hover": { bgcolor: theme.palette.action.hover },
                }}
              >
                <Box sx={{ minWidth: 0, flex: 1 }}>
                  <Typography noWrap sx={{ fontSize: 11, fontWeight: 600 }}>
                    {name}
                  </Typography>
                  {desc && (
                    <Typography
                      noWrap
                      sx={{ fontSize: 11, color: "text.secondary" }}
                    >
                      {desc}
                    </Typography>
                  )}
                </Box>
                {/* The guard refuses this click; say so before it. */}
                <Box sx={{ display: "flex", alignItems: "center", gap: 0.5 }}>
                  {pendingNames.includes(name) && (
                    <CircularProgress
                      size={14}
                      role="status"
                      aria-label="Saving"
                    />
                  )}
                  <CustomTooltip
                    show={isOnlyEnabledTool(connector, name)}
                    arrow
                    size="small"
                    placement="left"
                    title={LAST_ENABLED_TOOL_HINT}
                  >
                    <Switch
                      size="small"
                      checked={enabled}
                      onChange={() => handleToolToggle(name)}
                    />
                  </CustomTooltip>
                </Box>
              </Box>
            );
          })}
        </Box>
      )}
    </Box>
  );
}

ConnectorDetail.propTypes = {
  loading: PropTypes.bool,
  signInNotice: PropTypes.shape({
    connectorId: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
    reason: PropTypes.string,
  }),
  onStartSignIn: PropTypes.func,
  onContinueSignIn: PropTypes.func,
  onCancelSignIn: PropTypes.func,
  signInError: PropTypes.shape({
    message: PropTypes.string,
    serverMessage: PropTypes.string,
  }),
  onSignInError: PropTypes.func,
  connector: PropTypes.shape({
    id: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
    name: PropTypes.string,
    description: PropTypes.string,
    server_url: PropTypes.string,
    auth_type: PropTypes.string,
    transport: PropTypes.string,
    is_verified: PropTypes.bool,
    is_active: PropTypes.bool,
    last_error: PropTypes.string,
    discovery_warning: PropTypes.string,
    discovered_tools: PropTypes.array,
    enabled_tool_names: PropTypes.array,
  }).isRequired,
  onEdit: PropTypes.func.isRequired,
  onDelete: PropTypes.func.isRequired,
  onRefresh: PropTypes.func.isRequired,
};

// ---------------------------------------------------------------------------
// Connector Editor (inline)
// ---------------------------------------------------------------------------
function ConnectorEditor({ connector, onSaved, onCancel }) {
  const isEdit = !!connector;
  const [form, setForm] = useState({
    name: "",
    server_url: "",
    transport: "streamable_http",
    auth_type: "none",
    auth_header_name: "",
    auth_header_value: "",
  });
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState(null);

  useEffect(() => {
    if (connector) {
      setForm({
        name: connector.name || "",
        server_url: connector.server_url || "",
        transport: connector.transport || "streamable_http",
        auth_type: connector.auth_type || "none",
        auth_header_name: connector.auth_header_name || "",
        auth_header_value: connector.auth_header_value || "",
      });
    }
  }, [connector]);

  const handleChange = (field) => (e) =>
    setForm((p) => ({ ...p, [field]: e.target.value }));

  const handleSave = async () => {
    if (!form.name.trim()) {
      setError("Name is required");
      return;
    }
    if (!form.server_url.trim()) {
      setError("Server URL is required");
      return;
    }
    setSaving(true);
    setError(null);
    try {
      const payload = buildConnectorSavePayload(form, {
        preserveEmptySecret: isEdit,
      });
      if (isEdit) {
        await updateConnector(connector.id, payload);
      } else {
        await createConnector(payload);
      }
      onSaved();
    } catch (err) {
      setError(
        err?.response?.data?.detail ||
          err?.response?.data?.error ||
          err?.message ||
          "Failed to save",
      );
    } finally {
      setSaving(false);
    }
  };

  return (
    <Box
      sx={{
        flex: 1,
        display: "flex",
        flexDirection: "column",
        overflow: "auto",
        p: 3,
      }}
    >
      <Typography sx={{ fontSize: 14, fontWeight: 600, mb: 2.5 }}>
        {isEdit ? "Edit Connector" : "Add Connector"}
      </Typography>

      {error && (
        <Alert severity="error" sx={{ mb: 2 }}>
          {error}
        </Alert>
      )}

      <Typography
        sx={{ fontSize: 11, fontWeight: 600, color: "text.secondary", mb: 0.5 }}
      >
        Name *
      </Typography>
      <TextField
        size="small"
        fullWidth
        placeholder="e.g. Linear, GitHub"
        value={form.name}
        onChange={handleChange("name")}
        sx={{
          mb: 2,
          "& .MuiInputBase-root": { fontSize: 11, borderRadius: "8px" },
        }}
      />

      <Typography
        sx={{ fontSize: 11, fontWeight: 600, color: "text.secondary", mb: 0.5 }}
      >
        Server URL *
      </Typography>
      <TextField
        size="small"
        fullWidth
        placeholder="https://mcp.example.com/mcp"
        value={form.server_url}
        onChange={handleChange("server_url")}
        sx={{
          mb: 2,
          "& .MuiInputBase-root": {
            fontSize: 11,
            borderRadius: "8px",
            fontFamily: "monospace",
          },
        }}
      />

      <Typography
        sx={{ fontSize: 11, fontWeight: 600, color: "text.secondary", mb: 0.5 }}
      >
        Transport
      </Typography>
      <FormControl size="small" fullWidth sx={{ mb: 2 }}>
        <Select
          value={form.transport}
          onChange={handleChange("transport")}
          sx={{ fontSize: 11, borderRadius: "8px" }}
        >
          <MenuItem value="streamable_http">Streamable HTTP</MenuItem>
          <MenuItem value="sse">SSE (Legacy)</MenuItem>
        </Select>
      </FormControl>

      <Typography
        sx={{ fontSize: 11, fontWeight: 600, color: "text.secondary", mb: 0.5 }}
      >
        Authentication
      </Typography>
      <FormControl size="small" fullWidth sx={{ mb: 2 }}>
        <Select
          value={form.auth_type}
          onChange={handleChange("auth_type")}
          sx={{ fontSize: 11, borderRadius: "8px" }}
        >
          <MenuItem value="none">None</MenuItem>
          <MenuItem value="oauth">OAuth 2.0</MenuItem>
          <MenuItem value="api_key">API Key</MenuItem>
          <MenuItem value="bearer">Bearer Token</MenuItem>
        </Select>
      </FormControl>

      {form.auth_type === "api_key" && (
        <>
          <Typography
            sx={{
              fontSize: 11,
              fontWeight: 600,
              color: "text.secondary",
              mb: 0.5,
            }}
          >
            Header Name
          </Typography>
          <TextField
            size="small"
            fullWidth
            placeholder="X-API-Key"
            value={form.auth_header_name}
            onChange={handleChange("auth_header_name")}
            sx={{
              mb: 2,
              "& .MuiInputBase-root": { fontSize: 11, borderRadius: "8px" },
            }}
          />
          <Typography
            sx={{
              fontSize: 11,
              fontWeight: 600,
              color: "text.secondary",
              mb: 0.5,
            }}
          >
            Header Value
          </Typography>
          <TextField
            size="small"
            fullWidth
            type="password"
            placeholder="sk-..."
            value={form.auth_header_value}
            onChange={handleChange("auth_header_value")}
            sx={{
              mb: 2,
              "& .MuiInputBase-root": { fontSize: 11, borderRadius: "8px" },
            }}
          />
        </>
      )}

      {form.auth_type === "bearer" && (
        <>
          <Typography
            sx={{
              fontSize: 11,
              fontWeight: 600,
              color: "text.secondary",
              mb: 0.5,
            }}
          >
            Bearer Token
          </Typography>
          <TextField
            size="small"
            fullWidth
            type="password"
            placeholder="token..."
            value={form.auth_header_value}
            onChange={handleChange("auth_header_value")}
            sx={{
              mb: 2,
              "& .MuiInputBase-root": { fontSize: 11, borderRadius: "8px" },
            }}
          />
        </>
      )}

      <Box sx={{ display: "flex", gap: 1, mt: 1 }}>
        <Button
          type="button"
          variant="contained"
          size="small"
          onClick={handleSave}
          disabled={saving}
        >
          {saving ? "Saving..." : isEdit ? "Save" : "Create"}
        </Button>
        <Button
          type="button"
          variant="outlined"
          size="small"
          onClick={onCancel}
        >
          Cancel
        </Button>
      </Box>
    </Box>
  );
}

ConnectorEditor.propTypes = {
  connector: PropTypes.shape({
    id: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
    name: PropTypes.string,
    server_url: PropTypes.string,
    transport: PropTypes.string,
    auth_type: PropTypes.string,
    auth_header_name: PropTypes.string,
    auth_header_value: PropTypes.string,
  }),
  onSaved: PropTypes.func.isRequired,
  onCancel: PropTypes.func.isRequired,
};
