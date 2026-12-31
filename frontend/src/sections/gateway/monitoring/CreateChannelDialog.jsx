import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  DialogTitle,
  DialogContent,
  DialogActions,
  Button,
  IconButton,
  TextField,
  Stack,
  Alert,
  MenuItem,
  Tooltip,
  Typography,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import { enqueueSnackbar } from "notistack";
import { replayBlockProps } from "src/utils/replay-block";
import axios, { endpoints } from "src/utils/axios";
import * as gatewayConfigHooks from "../providers/hooks/useGatewayConfig";
import { GatewayIcon } from "../shell/gateway-icons";
import { fieldRowSx } from "../components/frame/fieldRow";
import {
  holdsStoredSecret,
  maskUrl,
  reportAlertingSaved,
  requestErrorMessage,
} from "./alertingModel";
import {
  ALERT_CHANNEL_TYPE_OPTIONS,
  invalidAlertHttpsUrl,
  requiresAlertHttps,
} from "../constants/alerting";

const createChannelConfigRequest = async ({ gatewayId, config }) => {
  const { data } = await axios.post(
    endpoints.gateway.updateConfig(gatewayId),
    config,
    { timeout: 30000 },
  );
  return data.result;
};

const useLocalCreateChannelConfig = () =>
  gatewayConfigHooks.useGatewayConfigWrite(
    createChannelConfigRequest,
    (queryClient) =>
      gatewayConfigHooks.refreshGatewayConfig(
        queryClient,
        ["agentcc-org-config"],
        ["agentcc-provider-health"],
      ),
    { meta: { errorHandled: true } },
  );

const useMockedCreateChannelConfig = () =>
  gatewayConfigHooks.useUpdateConfig({ meta: { errorHandled: true } });

const hasGatewayConfigWrite = (() => {
  try {
    return typeof gatewayConfigHooks.useGatewayConfigWrite === "function";
  } catch {
    return false;
  }
})();

const useCreateChannelConfig = hasGatewayConfigWrite
  ? useLocalCreateChannelConfig
  : useMockedCreateChannelConfig;

// Header rows as the form edits them. A stored value reads back masked: its
// row starts blank and keeps the stored value unless the user types one.
function headerRows(headers) {
  if (!headers || typeof headers !== "object") return [];
  return Object.entries(headers).map(([key, value]) =>
    holdsStoredSecret(value)
      ? { key, value: "", saved: value, originalKey: key }
      : { key, value: String(value ?? ""), saved: null, originalKey: key },
  );
}

/**
 * Add a notification channel, or, given `channel`, edit it in place: the same
 * fields as create (name, type, URL and, for a webhook, headers). A URL or
 * header value stored as a credential reads back masked; left blank, the saved
 * value is kept. Renaming a channel renames it in the rules that notify it.
 */
const CreateChannelDialog = ({
  open,
  onClose,
  gatewayId,
  existingChannels = [],
  channel = null,
  usedBy = 0,
}) => {
  const editing = Boolean(channel);
  const savedUrl =
    editing && holdsStoredSecret(channel.url) ? channel.url : null;
  const [name, setName] = useState(editing ? channel.name || "" : "");
  const [type, setType] = useState(
    editing ? channel.type || "webhook" : "webhook",
  );
  const [url, setUrl] = useState(editing && !savedUrl ? channel.url || "" : "");
  const [headers, setHeaders] = useState(
    editing ? headerRows(channel.headers) : [],
  );
  const savedSigning = channel?.signing_secret ?? channel?.signingSecret;
  const savedRouting = channel?.routing_key ?? channel?.routingKey;
  const [signingSecret, setSigningSecret] = useState("");
  const [routingKey, setRoutingKey] = useState("");

  // The form shows a refused save itself.
  const createConfig = useCreateChannelConfig();
  const updateChannel = gatewayConfigHooks.useUpdateAlertChannel();
  const pending = editing ? updateChannel.isPending : createConfig.isPending;

  const trimmedName = name.trim();
  const duplicateName = existingChannels.some(
    (c) => c?.name === trimmedName && (!editing || c?.name !== channel.name),
  );
  const urlKept = Boolean(savedUrl) && !url.trim();
  const hasUrl = Boolean(url.trim()) || urlKept;
  const requiresHttps = requiresAlertHttps(
    type,
    signingSecret.trim() || savedSigning,
  );
  const httpsUrlInvalid =
    requiresHttps && invalidAlertHttpsUrl(urlKept ? savedUrl : url);
  const urlChanged =
    editing &&
    (savedUrl ? !urlKept : url.trim() !== (channel.url || "").trim());
  const signingNeedsReentry =
    type === "webhook" &&
    urlChanged &&
    Boolean(savedSigning) &&
    !signingSecret.trim();
  const routingKeyMissing =
    type === "pagerduty" && !routingKey.trim() && (!savedRouting || urlChanged);
  // A saved header value is sent only to the URL it was saved for.
  const headersNeedReentry =
    type === "webhook" &&
    urlChanged &&
    headers.some((h) => h.saved && !h.value && h.key.trim());
  // A saved header value is kept only under the name it was saved with: the
  // backend refuses it under a new name (OrgConfigSecretMissing), so a
  // renamed row needs its value typed again rather than being dropped.
  const renamedHeaderNeedsValue = (h) =>
    Boolean(h.saved) &&
    !h.value &&
    Boolean(h.key.trim()) &&
    h.key.trim() !== h.originalKey;
  const headersRenamedWithoutValue =
    type === "webhook" && headers.some(renamedHeaderNeedsValue);
  const blankNewHeader =
    type === "webhook" &&
    headers.some((h) => h.key.trim() && !h.saved && !h.value);
  const typeChangedWithSavedUrl =
    editing && urlKept && type !== (channel.type || "webhook");
  const canSave =
    Boolean(trimmedName) &&
    !duplicateName &&
    (type === "log" || hasUrl) &&
    !headersNeedReentry &&
    !headersRenamedWithoutValue &&
    !blankNewHeader &&
    !typeChangedWithSavedUrl &&
    !httpsUrlInvalid &&
    !signingNeedsReentry &&
    !routingKeyMissing &&
    !pending;

  const resetForm = () => {
    setName("");
    setType("webhook");
    setUrl("");
    setHeaders([]);
    setSigningSecret("");
    setRoutingKey("");
  };

  const handleClose = () => {
    if (!editing) resetForm();
    onClose();
  };

  const headerMap = () => {
    const out = {};
    headers.forEach((h) => {
      const key = h.key.trim();
      if (!key) return;
      // A blank saved row keeps its stored value, under its stored name only.
      if (h.saved && !h.value && key === h.originalKey) out[key] = h.saved;
      else if (h.value) out[key] = h.value;
    });
    return out;
  };

  const buildChannel = () => {
    const next = { name: trimmedName, type };
    if (type !== "log") next.url = urlKept ? savedUrl : url.trim();
    if (type === "webhook") {
      const map = headerMap();
      if (Object.keys(map).length || editing) next.headers = map;
    }
    if (type === "webhook" && signingSecret.trim())
      next.signing_secret = signingSecret.trim();
    if (type === "pagerduty" && routingKey.trim())
      next.routing_key = routingKey.trim();
    return next;
  };

  const handleCreate = () => {
    if (!canSave) return;
    const created = buildChannel();
    if (created.headers && !Object.keys(created.headers).length) {
      delete created.headers;
    }

    // Send the whole array, for the same reason the rule dialog does: a
    // name-keyed object would replace a channels array saved from
    // Settings → Alerting.
    const channels = [...existingChannels, created];

    createConfig.mutate(
      { gatewayId, config: { alerting: { channels } } },
      {
        onSuccess: (result) => {
          reportAlertingSaved(result, `Channel "${trimmedName}" created`);
          handleClose();
        },
      },
    );
  };

  const handleEdit = () => {
    if (!canSave) return;
    updateChannel.mutate(
      { gatewayId, name: channel.name, channel: buildChannel() },
      {
        onSuccess: () => {
          enqueueSnackbar(`Channel "${trimmedName}" updated`, {
            variant: "success",
          });
          handleClose();
        },
      },
    );
  };

  const setHeader = (index, patch) =>
    setHeaders((rows) =>
      rows.map((row, i) => (i === index ? { ...row, ...patch } : row)),
    );

  const mutation = editing ? updateChannel : createConfig;
  const errorMessage = mutation.isError
    ? requestErrorMessage(
        mutation.error,
        editing
          ? "The channel could not be saved"
          : "The channel could not be created",
        { channels: existingChannels, names: [channel?.name, trimmedName] },
      )
    : null;

  const submitLabel = editing
    ? pending
      ? "Saving..."
      : "Save changes"
    : pending
      ? "Creating..."
      : "Add channel";

  return (
    <ClosableDialog
      open={open}
      onClose={handleClose}
      maxWidth={false}
      PaperProps={{ sx: { maxWidth: 720 } }}
      fullWidth
    >
      <DialogTitle>
        {editing ? `Edit channel ${channel.name}` : "Add notification channel"}
      </DialogTitle>
      <DialogContent>
        <Stack spacing={2} mt={1}>
          {editing && usedBy > 0 && (
            <Typography typography="s2" color="text.secondary">
              {usedBy === 1
                ? "1 rule notifies this channel."
                : `${usedBy} rules notify this channel.`}{" "}
              Renaming it renames it in those rules, so they keep sending to it.
            </Typography>
          )}
          <TextField
            label="Channel name"
            fullWidth
            required
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="e.g., slack-alerts"
            error={duplicateName}
            helperText={
              duplicateName
                ? "A channel with this name already exists. Choose a different " +
                  "name to keep existing alert destinations unchanged."
                : undefined
            }
          />
          <TextField
            label="Type"
            select
            fullWidth
            value={type}
            onChange={(e) => setType(e.target.value)}
            error={typeChangedWithSavedUrl}
            helperText={
              typeChangedWithSavedUrl
                ? "Enter the URL again to change the type: the saved URL is kept " +
                  "only for the same type."
                : undefined
            }
          >
            {ALERT_CHANNEL_TYPE_OPTIONS.map((t) => (
              <MenuItem key={t.value} value={t.value}>
                {t.label}
              </MenuItem>
            ))}
          </TextField>
          {type !== "log" && (
            // The URL and the header values can hold a token: not in replay.
            <TextField
              {...replayBlockProps()}
              label="URL / Endpoint"
              fullWidth
              required={!savedUrl}
              value={url}
              onChange={(e) => setUrl(e.target.value)}
              error={httpsUrlInvalid}
              placeholder={
                savedUrl
                  ? "Saved URL kept"
                  : type === "slack"
                    ? "https://hooks.slack.com/..."
                    : requiresHttps
                      ? "https://..."
                      : "Endpoint URL"
              }
              helperText={
                httpsUrlInvalid
                  ? "This channel requires an https URL."
                  : savedUrl
                    ? `Saved URL (${maskUrl(savedUrl)}) is kept. Enter a new URL ` +
                      "to replace it."
                    : undefined
              }
            />
          )}
          {type === "webhook" && (
            <Stack spacing={1}>
              <Typography typography="label_md" color="text.primary">
                Headers
              </Typography>
              {headers.map((header, index) => (
                <Stack
                  key={index}
                  direction="row"
                  spacing={1}
                  alignItems="center"
                  sx={fieldRowSx}
                >
                  <TextField
                    label="Header name"
                    size="small"
                    value={header.key}
                    onChange={(e) => setHeader(index, { key: e.target.value })}
                    sx={{ flex: 1 }}
                  />
                  <TextField
                    {...replayBlockProps()}
                    label="Value"
                    size="small"
                    value={header.value}
                    onChange={(e) =>
                      setHeader(index, { value: e.target.value })
                    }
                    placeholder={header.saved ? "Saved value kept" : ""}
                    error={
                      (Boolean(header.saved) && urlChanged && !header.value) ||
                      renamedHeaderNeedsValue(header)
                    }
                    sx={{ flex: 1.4 }}
                  />
                  <Tooltip title="Remove header">
                    <IconButton
                      size="small"
                      aria-label={`Remove header ${header.key || index + 1}`}
                      onClick={() =>
                        setHeaders((rows) => rows.filter((_, i) => i !== index))
                      }
                    >
                      <GatewayIcon name="trash" size={16} />
                    </IconButton>
                  </Tooltip>
                </Stack>
              ))}
              {headersNeedReentry && (
                <Typography typography="s3" color="error.main">
                  A new URL needs its header values entered again: saved values
                  are sent only to the URL they were saved for.
                </Typography>
              )}
              {headersRenamedWithoutValue && !headersNeedReentry && (
                <Typography typography="s3" color="error.main">
                  A renamed header needs its value entered again: a saved value
                  is kept only under the name it was saved with.
                </Typography>
              )}
              <Button
                size="small"
                variant="outlined"
                sx={{ alignSelf: "flex-start" }}
                startIcon={<GatewayIcon name="plus" size={14} />}
                onClick={() =>
                  setHeaders((rows) => [
                    ...rows,
                    { key: "", value: "", saved: null, originalKey: null },
                  ])
                }
              >
                Add header
              </Button>
            </Stack>
          )}
          {type === "webhook" && (
            <TextField
              label="Signing secret"
              type="password"
              fullWidth
              value={signingSecret}
              onChange={(e) => setSigningSecret(e.target.value)}
              placeholder={savedSigning ? "Saved secret kept" : "Optional"}
              error={signingNeedsReentry}
              helperText={
                signingNeedsReentry
                  ? "Enter the signing secret again for the new URL."
                  : "Used for X-Signature-256 request signing."
              }
            />
          )}
          {type === "pagerduty" && (
            <TextField
              label="PagerDuty routing key"
              type="password"
              fullWidth
              value={routingKey}
              onChange={(e) => setRoutingKey(e.target.value)}
              placeholder={savedRouting ? "Saved key kept" : "Routing key"}
              error={routingKeyMissing}
              helperText={
                routingKeyMissing ? "A routing key is required." : undefined
              }
            />
          )}
          {errorMessage && <Alert severity="error">{errorMessage}</Alert>}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={handleClose}>Cancel</Button>
        <Button
          variant="contained"
          color="primary"
          onClick={editing ? handleEdit : handleCreate}
          disabled={!canSave}
        >
          {submitLabel}
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
};

CreateChannelDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  gatewayId: PropTypes.string,
  existingChannels: PropTypes.arrayOf(PropTypes.object),
  channel: PropTypes.object,
  usedBy: PropTypes.number,
};

export default CreateChannelDialog;
