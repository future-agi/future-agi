import React, { useEffect, useRef, useState } from "react";
import FormControlLabel from "@mui/material/FormControlLabel";
import Switch from "@mui/material/Switch";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import AlertTitle from "@mui/material/AlertTitle";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Collapse from "@mui/material/Collapse";
import CircularProgress from "@mui/material/CircularProgress";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import MenuItem from "@mui/material/MenuItem";
import Stack from "@mui/material/Stack";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { enqueueSnackbar as enqueueNotice } from "notistack";
import { ClosableDialog } from "src/components/custom-dialog";

import { isSavedButNotApplied } from "../../providers/hooks/useGatewayConfig";

import { apiErrorMessage } from "../api";
import { useUpdateMCPServer } from "../hooks/useMCPConfig";
import { useMCPProbe } from "../hooks/useMCPProbe";
import { hasStoredCredential } from "../utils";
import {
  TTL_KEYS,
  carriedFields,
  parseHeaderNames,
  probeAuth,
  probeMessage,
  refusedHeaderName,
  serverForm,
  storedForwardHeaders,
  storedTimeoutMs,
} from "./catalog";
import {
  SERVER_ID_MAX_LENGTH,
  SERVER_ID_RULE,
  SERVER_ID_TAKEN,
  isServerIdAllowed,
  isServerIdRefusal,
} from "./serverIdRule";
import RuntimeNotice from "../runtimeNotice";
import useCardLayout from "../../components/useCardLayout";

const SECRET_LABEL = { bearer: "bearer token", api_key: "API key" };

const NEW_AUTH = [
  { value: "none", label: "None" },
  { value: "bearer", label: "Bearer token" },
  { value: "api_key", label: "API key" },
];

const TRANSPORTS = [
  { value: "http", label: "Streamable HTTP (2025-03-26)" },
  { value: "sse", label: "Legacy HTTP+SSE (2024-11-05)" },
];

const TIMEOUT_RULE = "The timeout is a whole number of milliseconds above 0.";
const TTL_RULE = "The tools cache TTL is a whole number of seconds.";

// On edit a stored secret is never shown or sent back. Its field says one is
// stored: left blank it is kept, and a typed value replaces it.
const STORED_PLACEHOLDER = "Stored, not shown";
const KEEP_STORED =
  "A credential is stored and never shown. Leave this blank to keep it; typing a new one replaces it.";

const STORED_AUTH = [
  { value: "keep", label: "Keep the stored credential" },
  { value: "bearer", label: "Bearer token (replace the stored one)" },
  { value: "api_key", label: "API key (replace the stored one)" },
  { value: "none", label: "None (Remove the stored credential)" },
];

// Save server settings independently of the live connection probe.
// Typed credentials remain write-only; saving does not activate MCP.
const AddMCPServerDialog = ({
  open,
  onClose,
  gatewayId,
  editServer,
  runtimeOff = false,
  canEdit = true,
  prefill = null,
  takenIds = [],
}) => {
  const isEditing = Boolean(editServer);
  // A new server's values from a registry entry ("Use this server"); an edit
  // keeps the saved server's own.
  const fromRegistry = isEditing ? null : prefill;
  const hasCredential =
    isEditing &&
    (editServer.hasCredential ?? hasStoredCredential(editServer.config));
  const updateMutation = useUpdateMCPServer();
  const probe = useMCPProbe();

  const [form, setForm] = useState(() => serverForm());
  const [probeResult, setProbeResult] = useState(null);
  // Below 640px a notice shows at the top, so it never covers the dialog's
  // Test connection / Cancel / Save row.
  const narrow = useCardLayout();
  const enqueueSnackbar = (message, options) =>
    enqueueNotice(
      message,
      narrow
        ? {
            ...options,
            anchorOrigin: { vertical: "top", horizontal: "center" },
          }
        : options,
    );
  const probeVersion = useRef(0);
  const probeAllowed = useRef(false);
  probeAllowed.current = open && !runtimeOff && canEdit;

  // A new server's ID is checked as it is typed, as the save sends it. A saved
  // server's ID is read-only and not checked again: the server accepted it.
  const typedServerId = form.server_id.trim();
  const serverIdBroken =
    !isEditing && typedServerId !== "" && !isServerIdAllowed(typedServerId);
  // Saving under an ID that is in use would replace that server.
  const serverIdTaken = !isEditing && takenIds.includes(typedServerId);

  // Set by a blocked submit, so the field that blocked it says why in place.
  const [submitTried, setSubmitTried] = useState(false);
  // A required field left empty says so as soon as focus leaves it, unless
  // focus went to Cancel or Close: the dialog is being dismissed.
  const [touched, setTouched] = useState({});
  const touch = (field) => (e) => {
    if (e?.relatedTarget?.closest?.("[data-dismiss], [aria-label='Close']"))
      return;
    setTouched((prev) => (prev[field] ? prev : { ...prev, [field]: true }));
  };
  // A refused submit is explained inside the dialog: a toast would sit on
  // top of the action row.
  const [notice, setNotice] = useState("");
  const [ttlError, setTtlError] = useState(false);
  const [timeoutError, setTimeoutError] = useState(false);
  const [headersError, setHeadersError] = useState("");
  // null until the user opens or closes it: it then starts open on a server
  // that has a timeout or forwarded headers.
  const [advancedChoice, setAdvancedChoice] = useState(null);
  const [secretError, setSecretError] = useState("");
  const serverIdMissing =
    (submitTried || touched.server_id) && !isEditing && typedServerId === "";
  const urlMissing = (submitTried || touched.url) && form.url.trim() === "";

  useEffect(() => {
    setSubmitTried(false);
    setTouched({});
    setNotice("");
    setTtlError(false);
    setTimeoutError(false);
    setHeadersError("");
    setAdvancedChoice(null);
    setSecretError("");
    setForm(
      fromRegistry
        ? {
            ...serverForm(),
            server_id: fromRegistry.serverId || "",
            url: fromRegistry.url || "",
            transport: fromRegistry.transport || "http",
          }
        : serverForm(editServer, hasCredential),
    );
    setProbeResult(null);
    probe.reset?.();
    // Ignore a request that settles after closing or opening another server.
    return () => {
      probeVersion.current += 1;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [editServer, open, hasCredential, fromRegistry]);

  const handleChange = (field) => (e) => {
    setNotice("");
    if (field === "toolsCacheTtl") setTtlError(false);
    if (field === "timeoutMs") setTimeoutError(false);
    if (field === "forwardHeaders") setHeadersError("");
    if (field === "token" || field === "apiKey" || field === "authType")
      setSecretError("");
    setForm((prev) => ({ ...prev, [field]: e.target.value }));
    if (
      ["url", "transport", "authType", "token", "apiKey", "header"].includes(
        field,
      )
    ) {
      probeVersion.current += 1;
      setProbeResult(null);
    }
  };

  const testConnection = async () => {
    if (!probeAllowed.current || probe.isPending || !form.url.trim()) return;
    const version = ++probeVersion.current;
    setProbeResult(null);
    try {
      const result = await probe.mutateAsync({
        url: form.url.trim(),
        transport: form.transport,
        ...probeAuth(form, editServer),
      });
      if (version === probeVersion.current && probeAllowed.current) {
        setProbeResult(probeMessage(result));
      }
    } catch (err) {
      if (version !== probeVersion.current || !probeAllowed.current) return;
      setProbeResult({
        ok: false,
        text: apiErrorMessage(err, "The connection test could not run."),
      });
    }
  };

  const handleSave = () => {
    if (!canEdit || updateMutation.isPending) return;
    setSubmitTried(true);
    setNotice("");
    setTtlError(false);
    setSecretError("");
    if (!form.server_id.trim()) {
      // The field shows why, inline.
      return;
    }
    if (serverIdBroken || serverIdTaken) {
      // The field shows why, inline.
      return;
    }
    if (!form.url.trim()) {
      // The field shows why, inline.
      return;
    }

    // An edit that leaves the TTL as it opened sends the stored value back,
    // under the name it was stored with (carriedFields).
    const ttl = form.toolsCacheTtl.trim();
    const ttlChanged =
      !isEditing || ttl !== serverForm(editServer, hasCredential).toolsCacheTtl;
    if (ttlChanged && ttl && !/^\d+$/.test(ttl)) {
      setTtlError(true);
      return;
    }

    // As with the TTL, a value the edit did not touch goes back as stored.
    const opened = serverForm(isEditing ? editServer : null, hasCredential);
    const timeout = form.timeoutMs.trim();
    const timeoutChanged = timeout !== opened.timeoutMs;
    if (timeoutChanged && timeout && !/^0*[1-9]\d*$/.test(timeout)) {
      setTimeoutError(true);
      setAdvancedChoice(true);
      return;
    }
    const headersChanged = form.forwardHeaders !== opened.forwardHeaders;
    const headerNames = headersChanged
      ? parseHeaderNames(form.forwardHeaders)
      : storedForwardHeaders(editServer?.config);
    const refusedHeader = headersChanged
      ? refusedHeaderName(headerNames)
      : null;
    if (refusedHeader) {
      setHeadersError(`"${refusedHeader}" cannot be forwarded.`);
      setAdvancedChoice(true);
      return;
    }

    const serverConfig = {
      ...(isEditing ? carriedFields(editServer.config) : {}),
      ...(isEditing && form.enabled !== undefined
        ? { enabled: form.enabled }
        : {}),
      transport: form.transport,
      url: form.url.trim(),
      ...(timeout
        ? {
            timeout_ms: timeoutChanged
              ? Number(timeout)
              : storedTimeoutMs(editServer?.config),
          }
        : {}),
      ...(headerNames.length ? { forward_headers: headerNames } : {}),
    };
    if (ttlChanged) {
      // A changed TTL is stored in seconds alone. Empty sends no value: the
      // gateway's default, 300 seconds (as 0 is).
      TTL_KEYS.forEach((key) => delete serverConfig[key]);
      if (ttl) serverConfig.tools_cache_ttl_seconds = Number(ttl);
    }

    if (form.authType === "bearer" || form.authType === "api_key") {
      const secret = (
        form.authType === "bearer" ? form.token : form.apiKey
      ).trim();
      if (secret) {
        serverConfig.auth = { type: form.authType };
        if (form.authType === "bearer") {
          serverConfig.auth.token = secret;
        } else {
          serverConfig.auth.header = form.header.trim() || "X-API-Key";
          serverConfig.auth.key = secret;
        }
      } else if (!hasCredential) {
        setSecretError(
          `Enter the ${SECRET_LABEL[form.authType]} to save this server`,
        );
        return;
      } else if (form.authType === "api_key") {
        // A blank key keeps the stored one. A new header name is sent alone:
        // the stored key goes in that header from now on. Otherwise no auth
        // is sent, and the backend keeps the stored credential.
        const header = form.header.trim();
        if (header && header !== serverForm(editServer, hasCredential).header) {
          serverConfig.auth = { type: "api_key", header };
        }
      }
    } else if (form.authType === "none" && hasCredential) {
      // The explicit way to drop a stored credential: the vault revokes it.
      serverConfig.auth = { type: "none" };
    }

    updateMutation.mutate(
      {
        gatewayId,
        serverId: form.server_id.trim(),
        config: serverConfig,
        ...(isEditing ? {} : { addOnly: true }),
      },
      {
        onSuccess: (result) => {
          if (result?.gateway_synced === false) {
            enqueueSnackbar(
              result.gateway_warning ||
                "Saved. The gateway has not picked it up yet.",
              { variant: "warning" },
            );
          } else {
            enqueueSnackbar(
              isEditing
                ? `Server "${form.server_id}" saved`
                : `Server "${form.server_id}" added`,
              { variant: "success" },
            );
          }
          onClose();
        },
        // A refused save shows in the dialog's own alert below, not a toast.
        onError: () => {},
      },
    );
  };

  const showAdvanced =
    advancedChoice ??
    (isEditing &&
      Boolean(
        storedTimeoutMs(editServer.config) ||
          storedForwardHeaders(editServer.config).length,
      ));
  // A stored transport this list does not know stays as it is.
  const transportOptions = TRANSPORTS.some((t) => t.value === form.transport)
    ? TRANSPORTS
    : [...TRANSPORTS, { value: form.transport, label: form.transport }];
  const authOptions = hasCredential ? STORED_AUTH : NEW_AUTH;
  const saveError = isServerIdRefusal(updateMutation.error)
    ? SERVER_ID_RULE
    : updateMutation.error?.message || "Failed to save server configuration";

  return (
    <ClosableDialog
      open={open}
      onClose={onClose}
      maxWidth={false}
      PaperProps={{ sx: { maxWidth: 720 } }}
      fullWidth
    >
      <DialogTitle>
        {isEditing
          ? `Edit ${form.server_id || "MCP server"}`
          : "Add MCP server"}
      </DialogTitle>
      <DialogContent>
        <Stack spacing={2.5} sx={{ mt: 1 }}>
          {/* The gateway's server config has no version: the entry's is
              shown so the server added is the one the registry lists. */}
          {fromRegistry?.registryName && (
            <Typography typography="s2" color="text.secondary">
              {`Filled in from the registry entry ${fromRegistry.registryName}${
                fromRegistry.version ? `, version ${fromRegistry.version}` : ""
              }.`}
            </Typography>
          )}
          <TextField
            label="Server ID"
            value={form.server_id}
            onChange={handleChange("server_id")}
            onBlur={touch("server_id")}
            disabled={isEditing}
            required
            fullWidth
            size="small"
            error={serverIdBroken || serverIdMissing || serverIdTaken}
            inputProps={{ maxLength: SERVER_ID_MAX_LENGTH }}
            helperText={
              serverIdMissing
                ? "Server ID is required"
                : serverIdTaken
                  ? SERVER_ID_TAKEN
                  : isEditing
                    ? "A server's ID does not change; its tools are named <id>__<tool>."
                    : `A short name, for example github or crm. ${SERVER_ID_RULE} Its tools are named <id>__<tool>.`
            }
          />

          <TextField
            label="URL"
            value={form.url}
            onChange={handleChange("url")}
            onBlur={touch("url")}
            required
            fullWidth
            size="small"
            placeholder="https://mcp.example.com/mcp"
            error={urlMissing}
            helperText={
              urlMissing
                ? "URL is required"
                : `The server's MCP endpoint (${form.transport === "sse" ? "HTTP+SSE" : "Streamable HTTP"}). Include its path. The server connects while MCP is on.`
            }
          />

          <TextField
            label="Transport"
            value={form.transport}
            onChange={handleChange("transport")}
            select
            fullWidth
            size="small"
            SelectProps={{ MenuProps: { disableScrollLock: true } }}
            inputProps={{ "data-testid": "mcp-server-transport-select" }}
          >
            {transportOptions.map((opt) => (
              <MenuItem key={opt.value} value={opt.value}>
                {opt.label}
              </MenuItem>
            ))}
          </TextField>

          <TextField
            label="Authentication"
            value={form.authType}
            onChange={handleChange("authType")}
            select
            fullWidth
            size="small"
            SelectProps={{ MenuProps: { disableScrollLock: true } }}
          >
            {authOptions.map((opt) => (
              <MenuItem key={opt.value} value={opt.value}>
                {opt.label}
              </MenuItem>
            ))}
          </TextField>

          {isEditing && (
            <Typography typography="s2" color="text.secondary">
              {hasCredential
                ? "Stored credential: set. It is never shown; keep it, replace it or remove it."
                : "Stored credential: not set"}
            </Typography>
          )}

          {form.authType === "bearer" && (
            <TextField
              label="Token"
              value={form.token}
              onChange={handleChange("token")}
              fullWidth
              size="small"
              type="password"
              autoComplete="new-password"
              placeholder={hasCredential ? STORED_PLACEHOLDER : undefined}
              error={Boolean(secretError)}
              helperText={
                secretError ||
                (hasCredential
                  ? `${KEEP_STORED} Format: Authorization: Bearer <token>.`
                  : "Format: Authorization: Bearer <token>. Write-only: stored in the vault, never shown again.")
              }
            />
          )}

          {form.authType === "api_key" && (
            <>
              <TextField
                label="Header name"
                value={form.header}
                onChange={handleChange("header")}
                fullWidth
                size="small"
                placeholder="X-API-Key"
                helperText={
                  hasCredential
                    ? "Left blank, the stored header is kept. A new name keeps the stored key, sent in that header."
                    : undefined
                }
              />
              <TextField
                label="Key"
                value={form.apiKey}
                onChange={handleChange("apiKey")}
                fullWidth
                size="small"
                type="password"
                autoComplete="new-password"
                placeholder={hasCredential ? STORED_PLACEHOLDER : undefined}
                error={Boolean(secretError)}
                helperText={
                  secretError ||
                  (hasCredential
                    ? KEEP_STORED
                    : "Write-only: stored in the vault, never shown again.")
                }
              />
            </>
          )}

          <TextField
            label="Tools cache TTL (seconds)"
            value={form.toolsCacheTtl}
            onChange={handleChange("toolsCacheTtl")}
            fullWidth
            size="small"
            inputProps={{ inputMode: "numeric" }}
            error={ttlError}
            helperText={
              ttlError
                ? TTL_RULE
                : "How often the gateway re-reads this server's tools, resources and prompts. Empty or 0 is 300 seconds."
            }
          />

          <Box>
            <Button
              variant="text"
              size="small"
              onClick={() => setAdvancedChoice(!showAdvanced)}
              aria-expanded={showAdvanced}
            >
              Advanced (timeout and forwarded headers)
            </Button>
            <Collapse in={showAdvanced} unmountOnExit>
              <Stack spacing={2.5} sx={{ mt: 1.5 }}>
                <TextField
                  label="Timeout (ms)"
                  value={form.timeoutMs}
                  onChange={handleChange("timeoutMs")}
                  fullWidth
                  size="small"
                  placeholder="30000"
                  inputProps={{ inputMode: "numeric" }}
                  error={timeoutError}
                  helperText={
                    timeoutError
                      ? TIMEOUT_RULE
                      : "How long the gateway waits for this server. Empty uses the gateway's own."
                  }
                />
                <TextField
                  label="Forwarded headers"
                  value={form.forwardHeaders}
                  onChange={handleChange("forwardHeaders")}
                  fullWidth
                  size="small"
                  placeholder="X-Tenant-Id, X-Request-Id"
                  error={Boolean(headersError)}
                  helperText={
                    headersError ||
                    "Request headers passed on to this server, separated by commas. Authorization and Cookie are never forwarded."
                  }
                />
              </Stack>
            </Collapse>
          </Box>

          {isEditing && (
            <Box>
              <FormControlLabel
                label="Enabled"
                control={
                  <Switch
                    checked={form.enabled !== false}
                    disabled={!canEdit || updateMutation.isPending}
                    onChange={(_, enabled) =>
                      setForm((prev) => ({ ...prev, enabled }))
                    }
                  />
                }
              />
              <Typography typography="s2" color="text.secondary">
                Allow this server to connect when MCP is on. Saving does not
                turn MCP on.
              </Typography>
            </Box>
          )}
          {runtimeOff && <RuntimeNotice />}
          {!runtimeOff && canEdit && !form.url.trim() && (
            <Typography typography="s2" color="text.secondary">
              Enter the server&apos;s URL to test the connection.
            </Typography>
          )}
          {!runtimeOff && probeResult && (
            <Alert
              role="status"
              severity={probeResult.ok ? "success" : "error"}
              sx={{ overflowWrap: "anywhere" }}
            >
              <AlertTitle>
                {probeResult.ok ? "Test passed" : "Test failed"}
              </AlertTitle>
              {probeResult.text}
            </Alert>
          )}

          {notice && <Alert severity="warning">{notice}</Alert>}
          {updateMutation.isError && (
            <Alert
              severity={
                isSavedButNotApplied(updateMutation.error) ? "warning" : "error"
              }
            >
              {saveError}
            </Alert>
          )}
        </Stack>
      </DialogContent>
      {/* Cancel and the save action stay together on one row; on a narrow
          screen only Test connection moves to its own row above them. */}
      <DialogActions disableSpacing sx={{ flexWrap: "wrap", gap: 1 }}>
        <Button
          variant="outlined"
          onClick={testConnection}
          disabled={
            runtimeOff || !canEdit || !form.url.trim() || probe.isPending
          }
          startIcon={
            probe.isPending ? (
              <CircularProgress size={14} color="inherit" />
            ) : null
          }
          sx={{ mr: "auto" }}
        >
          Test connection
        </Button>
        <Box sx={{ display: "flex", flexWrap: "nowrap", gap: 1, ml: "auto" }}>
          <Button variant="text" color="inherit" onClick={onClose} data-dismiss>
            Cancel
          </Button>
          <Button
            variant="contained"
            color="primary"
            onClick={handleSave}
            disabled={!canEdit || updateMutation.isPending}
            sx={{ whiteSpace: "nowrap" }}
          >
            {updateMutation.isPending
              ? "Saving…"
              : isEditing
                ? "Save"
                : probeResult?.ok && !runtimeOff
                  ? "Save server"
                  : "Add server"}
          </Button>
        </Box>
      </DialogActions>
    </ClosableDialog>
  );
};

AddMCPServerDialog.propTypes = {
  runtimeOff: PropTypes.bool,
  canEdit: PropTypes.bool,
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  gatewayId: PropTypes.string,
  editServer: PropTypes.shape({
    serverId: PropTypes.string,
    server_id: PropTypes.string,
    config: PropTypes.object,
    hasCredential: PropTypes.bool,
    storedHeader: PropTypes.string,
  }),
  prefill: PropTypes.shape({
    serverId: PropTypes.string,
    url: PropTypes.string,
    transport: PropTypes.oneOf(["http", "sse"]),
    registryName: PropTypes.string,
    version: PropTypes.string,
  }),
  takenIds: PropTypes.arrayOf(PropTypes.string),
};

export default AddMCPServerDialog;
