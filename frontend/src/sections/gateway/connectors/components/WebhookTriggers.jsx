import React, { useEffect, useId, useRef, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import CircularProgress from "@mui/material/CircularProgress";
import TextField from "@mui/material/TextField";
import ToggleButton from "@mui/material/ToggleButton";
import ToggleButtonGroup from "@mui/material/ToggleButtonGroup";
import Typography from "@mui/material/Typography";

import ConfirmDialog from "src/sections/gateway/components/ConfirmDialog";
import { fDateTime } from "src/utils/format-time";

import { DetailSection, GatewayStatusChip } from "../../components/frame";
import CopyReferenceButton from "../../mcp/components/CopyReferenceButton";
import { clientSecretProblem, refusalText } from "../connect-request";
import {
  useConnectorWebhooks,
  useWebhookSecret,
} from "../hooks/useConnectorWebhooks";
import { DisclosureButton } from "./chips";

const GENERATED = "generated";
const VENDOR = "vendor";
const MIN_SECRET_CHARS = 8;
const MAX_SECRET_CHARS = 512;

function vendorSecretProblem(value) {
  if (!value) return "Enter the signing secret to save.";
  const problem = clientSecretProblem(value);
  if (problem) return problem;
  if (value.length < MIN_SECRET_CHARS || value.length > MAX_SECRET_CHARS)
    return `A signing secret has ${MIN_SECRET_CHARS} to ${MAX_SECRET_CHARS} characters.`;
  return null;
}

// The secret we generated. It is asked for on a click, lives only in this
// component, and goes when the reader hides it, leaves or picks another event.
function GeneratedSecret({ event, appName, secrets }) {
  const [shown, setShown] = useState(null);
  const [error, setError] = useState(null);
  const [confirming, setConfirming] = useState(false);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const ask = async (action) => {
    setError(null);
    try {
      const result = await action(event.event);
      if (mounted.current) setShown(result.secret);
    } catch (err) {
      if (mounted.current) setError(refusalText(err));
    } finally {
      if (mounted.current) setConfirming(false);
    }
  };
  return (
    <>
      <Typography typography="s2" color="text.secondary">
        {`Enter this secret at ${appName} as the webhook's signing secret.`}
      </Typography>
      {shown && (
        <TextField
          fullWidth
          size="small"
          label="Signing secret"
          value={shown}
          InputProps={{ readOnly: true }}
          inputProps={{ spellCheck: false }}
        />
      )}
      {error && <Alert severity="error">{error}</Alert>}
      <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap" }}>
        {shown ? (
          <>
            <CopyReferenceButton value={shown} label="Copy signing secret" />
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              onClick={() => setShown(null)}
            >
              Hide
            </Button>
          </>
        ) : (
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            disabled={secrets.isPending}
            onClick={() => ask(secrets.reveal)}
          >
            Reveal signing secret
          </Button>
        )}
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          disabled={secrets.isPending}
          onClick={() => setConfirming(true)}
        >
          Rotate
        </Button>
      </Box>
      <ConfirmDialog
        open={confirming}
        onClose={() => setConfirming(false)}
        onConfirm={() => ask(secrets.rotate)}
        title="Rotate this signing secret?"
        message={`Events signed with the current secret are refused at once. Enter the new secret at ${appName} to receive them again.`}
        confirmLabel="Rotate"
        confirmColor="error"
        isLoading={secrets.isPending}
      />
    </>
  );
}

// The secret the vendor issued. As with an OAuth client secret (OwnOAuthApp),
// the field is uncontrolled: what is typed is never in React state, is read
// once on Save and cleared at once, and is never shown again.
function VendorSecret({ event, appName, secrets, onSetup }) {
  const secretRef = useRef(null);
  const guideId = useId();
  const [problem, setProblem] = useState(vendorSecretProblem(""));
  const [error, setError] = useState(null);
  const [confirming, setConfirming] = useState(false);
  const save = async (submit) => {
    submit.preventDefault();
    if (secrets.isPending) return;
    const typed = secretRef.current?.value ?? "";
    const found = vendorSecretProblem(typed);
    setProblem(found);
    setError(null);
    if (found) return;
    secretRef.current.value = "";
    setProblem(vendorSecretProblem(""));
    try {
      onSetup(await secrets.save(event.event, typed));
    } catch (err) {
      setError(refusalText(err, typed));
    }
  };
  const clear = async () => {
    setError(null);
    try {
      onSetup(await secrets.clear(event.event));
    } catch (err) {
      setError(refusalText(err));
    } finally {
      setConfirming(false);
    }
  };
  return (
    <Box
      component="form"
      noValidate
      onSubmit={save}
      sx={{ display: "flex", flexDirection: "column", gap: 1 }}
    >
      <Typography typography="s2" color="text.secondary">
        {`Paste the signing secret ${appName} shows for this webhook. Only events signed with it are accepted.`}
      </Typography>
      {event.has_vendor_secret && (
        <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
          <GatewayStatusChip tone="healthy" label="Configured" />
          <Typography typography="s2" color="text.secondary">
            {`Saved ${fDateTime(event.vendor_secret_set_at)}`}
          </Typography>
        </Box>
      )}
      <TextField
        size="small"
        type="password"
        label={
          event.has_vendor_secret ? "New signing secret" : "Signing secret"
        }
        inputRef={secretRef}
        defaultValue=""
        autoComplete="new-password"
        onChange={(change) =>
          setProblem(vendorSecretProblem(change.target.value))
        }
        helperText="Stored encrypted, and never shown again."
        inputProps={{ spellCheck: false, autoCapitalize: "off" }}
      />
      {error && <Alert severity="error">{error}</Alert>}
      {problem && !secrets.isPending && (
        <Typography id={guideId} typography="s2" color="text.secondary">
          {problem}
        </Typography>
      )}
      <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap" }}>
        <Button
          type="submit"
          size="small"
          variant="contained"
          color="primary"
          aria-describedby={problem ? guideId : undefined}
          disabled={secrets.isPending || Boolean(problem)}
        >
          Save
        </Button>
        {event.has_vendor_secret && (
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            disabled={secrets.isPending}
            onClick={() => setConfirming(true)}
          >
            Clear
          </Button>
        )}
      </Box>
      <ConfirmDialog
        open={confirming}
        onClose={() => setConfirming(false)}
        onConfirm={clear}
        title="Clear this signing secret?"
        message={`Events that ${appName} signs with it are refused at once. A new Future AGI secret takes its place.`}
        confirmLabel="Clear"
        confirmColor="error"
        isLoading={secrets.isPending}
      />
    </Box>
  );
}

function healthText({ health }) {
  if (!health.last_received_at) return "No event received yet.";
  return `Last event received ${fDateTime(health.last_received_at)}.`;
}

function WebhookEvent({ event, appName, serverId, canManage, onSetup }) {
  const secrets = useWebhookSecret(serverId);
  const [mode, setMode] = useState(
    event.has_vendor_secret || event.vendor_issued ? VENDOR : GENERATED,
  );
  const labelId = useId();
  return (
    <Box
      sx={{ display: "flex", flexDirection: "column", gap: 1.5, pt: 1, pb: 1 }}
    >
      {event.webhook_url ? (
        <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
          <TextField
            fullWidth
            size="small"
            label="Webhook endpoint URL"
            value={event.webhook_url}
            InputProps={{ readOnly: true }}
            inputProps={{ spellCheck: false }}
          />
          <Box>
            <CopyReferenceButton
              value={event.webhook_url}
              label="Copy webhook URL"
            />
          </Box>
        </Box>
      ) : (
        <Alert severity="warning">
          {`${appName} signs the address it calls, and this deployment has not set its public gateway address. Ask whoever runs it to set server.connector_trigger_public_url.`}
        </Alert>
      )}
      {canManage ? (
        <Box
          role="group"
          aria-labelledby={labelId}
          sx={{ display: "flex", flexDirection: "column", gap: 1 }}
        >
          <Typography
            id={labelId}
            typography="s2"
            fontWeight="fontWeightMedium"
            color="text.primary"
          >
            Signing secret
          </Typography>
          <ToggleButtonGroup
            exclusive
            size="small"
            aria-label="Whose signing secret"
            value={mode}
            onChange={(_event, next) => next && setMode(next)}
            sx={{ alignSelf: "flex-start" }}
          >
            <ToggleButton value={GENERATED}>Future AGI secret</ToggleButton>
            <ToggleButton value={VENDOR}>Vendor secret</ToggleButton>
          </ToggleButtonGroup>
          {mode === VENDOR && (
            <VendorSecret
              event={event}
              appName={appName}
              secrets={secrets}
              onSetup={onSetup}
            />
          )}
          {mode === GENERATED &&
            (event.has_vendor_secret ? (
              <Typography typography="s2" color="text.secondary">
                {`This event uses the secret from ${appName}. Clear it under Vendor secret to use one from Future AGI.`}
              </Typography>
            ) : (
              <>
                {event.vendor_issued && (
                  <Typography typography="s2" color="text.secondary">
                    {`${appName} usually issues its own secret. Use Vendor secret unless it lets you enter one.`}
                  </Typography>
                )}
                <GeneratedSecret
                  event={event}
                  appName={appName}
                  secrets={secrets}
                />
              </>
            ))}
        </Box>
      ) : (
        <Typography typography="s2" color="text.secondary">
          Only an Owner or Admin can see or change the signing secret.
        </Typography>
      )}
      <Typography typography="s2" color="text.secondary">
        {healthText(event)}
      </Typography>
    </Box>
  );
}

// Webhook setup of a connected app: for each event it can send, the address to
// register with the vendor and the secret its deliveries are verified with.
// Nothing is drawn for a connection that is not connected.
export default function WebhookTriggers({
  appName,
  serverId,
  orgId,
  viewerId,
  status,
}) {
  const { setup, isPending, isError, notConnected, refetch, keep } =
    useConnectorWebhooks(serverId, { orgId, viewerId, status });
  const [open, setOpen] = useState(null);
  const idPrefix = useId();
  if (notConnected || (setup && !setup.events.length)) return null;
  return (
    <DetailSection title="Webhook triggers">
      <Typography typography="s2" color="text.secondary">
        {`Events from ${appName} can start your agents. Register each event you need in ${appName}: every event has its own address and signing secret.`}
      </Typography>
      {isPending && (
        <CircularProgress size={16} aria-label="Loading webhook triggers" />
      )}
      {isError && (
        <Alert
          severity="error"
          action={
            <Button size="small" color="inherit" onClick={() => refetch()}>
              Try again
            </Button>
          }
        >
          Webhook setup could not be loaded.
        </Alert>
      )}
      {setup && (
        <Box component="ul" sx={{ listStyle: "none", m: 0, p: 0 }}>
          {setup.events.map((event, index) => {
            const panelId = `${idPrefix}-${index}`;
            const expanded = open === event.event;
            return (
              <Box
                component="li"
                key={event.event}
                sx={{ py: 1, borderTop: "1px solid", borderColor: "divider" }}
              >
                <Box
                  sx={{
                    display: "flex",
                    alignItems: "flex-start",
                    justifyContent: "space-between",
                    gap: 1,
                  }}
                >
                  <Box sx={{ minWidth: 0 }}>
                    <Typography
                      typography="s1"
                      color="text.primary"
                      sx={{ overflowWrap: "anywhere" }}
                    >
                      {event.event}
                    </Typography>
                    <Typography typography="s2" color="text.secondary">
                      {event.description}
                    </Typography>
                  </Box>
                  <DisclosureButton
                    open={expanded}
                    controls={panelId}
                    onToggle={() => setOpen(expanded ? null : event.event)}
                  >
                    Set up
                    <Box
                      component="span"
                      sx={{
                        position: "absolute",
                        width: "1px",
                        height: "1px",
                        overflow: "hidden",
                        clipPath: "inset(50%)",
                      }}
                    >
                      {` ${event.event}`}
                    </Box>
                  </DisclosureButton>
                </Box>
                {expanded && (
                  <Box id={panelId}>
                    <WebhookEvent
                      event={event}
                      appName={appName}
                      serverId={serverId}
                      canManage={setup.can_manage}
                      onSetup={keep}
                    />
                  </Box>
                )}
              </Box>
            );
          })}
        </Box>
      )}
    </DetailSection>
  );
}

const eventShape = PropTypes.shape({
  event: PropTypes.string.isRequired,
  webhook_url: PropTypes.string,
  has_vendor_secret: PropTypes.bool.isRequired,
  vendor_secret_set_at: PropTypes.string,
  vendor_issued: PropTypes.bool.isRequired,
  health: PropTypes.shape({ last_received_at: PropTypes.string }).isRequired,
});
const secretsShape = PropTypes.shape({
  isPending: PropTypes.bool.isRequired,
  reveal: PropTypes.func.isRequired,
  rotate: PropTypes.func.isRequired,
  save: PropTypes.func.isRequired,
  clear: PropTypes.func.isRequired,
});
GeneratedSecret.propTypes = {
  event: eventShape.isRequired,
  appName: PropTypes.string.isRequired,
  secrets: secretsShape.isRequired,
};
VendorSecret.propTypes = {
  event: eventShape.isRequired,
  appName: PropTypes.string.isRequired,
  secrets: secretsShape.isRequired,
  onSetup: PropTypes.func.isRequired,
};
WebhookEvent.propTypes = {
  event: eventShape.isRequired,
  appName: PropTypes.string.isRequired,
  serverId: PropTypes.string.isRequired,
  canManage: PropTypes.bool,
  onSetup: PropTypes.func.isRequired,
};
WebhookTriggers.propTypes = {
  appName: PropTypes.string.isRequired,
  serverId: PropTypes.string.isRequired,
  orgId: PropTypes.string,
  viewerId: PropTypes.string,
  status: PropTypes.string,
};
