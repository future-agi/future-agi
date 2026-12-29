import React, { useEffect, useId, useReducer, useRef, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { useSnackbar } from "notistack";

import { useDeploymentsApi } from "../../api/DeploymentsApiContext";
import { isUncertain, newIdempotencyKey } from "../../api/idempotency";
import { useDeploymentMutation } from "../../api/queries";
import { callExample, callWords } from "../../lib/callExample";
import { servingRevision } from "../../lib/deploymentStatus";
import { absoluteTime } from "../../lib/format";
import { holdOf } from "../../lib/holdState";
import { isHostOnly } from "../../lib/reach";
import { isNotSent } from "../../lib/switchover";
import { manageAction } from "../manage/manageActions";
import {
  CopyableValue,
  DangerButton,
  FeedbackBanners,
  MONO_FONT,
  RoleReadOnlyNotice,
  SettingsCard,
  Unread,
  errorText,
  isFeatureUnavailable,
} from "./SettingsPrimitives";
import { useMake } from "./useMake";

function AccessKeysCard({ deployment, canManage, onUpdated }) {
  const api = useDeploymentsApi();
  // Undefined while they are being read; null when they could not be read.
  const [keys, setKeys] = useState(undefined);
  const [restartRequired, setRestartRequired] = useState(false);
  const [unavailable, setUnavailable] = useState(false);
  const [name, setName] = useState("");
  const [mintedSecret, setMintedSecret] = useState(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const [makeKey, noteKeys] = useMake(
    deployment.id,
    "ak-create",
    "Failed to create access key.",
  );
  // The key of each rotation without a clear answer, by access key.
  const rotations = useRef(new Map());

  /** Gives the keys, or null when they could not be read. */
  const load = async () => {
    if (typeof api?.listAccessKeys !== "function") return null;
    try {
      const res = await api.listAccessKeys(deployment.id);
      const rows = Array.isArray(res?.keys) ? res.keys : [];
      setKeys(rows);
      noteKeys(rows);
      setRestartRequired(res?.restartRequired === true);
      setUnavailable(false);
      return rows;
    } catch (err) {
      // What was read once is there: a later reading that fails takes nothing away.
      if (!keys && isFeatureUnavailable(err)) setUnavailable(true);
      else setError(errorText(err, "Failed to load access keys."));
      setKeys((before) => before ?? null);
      return null;
    }
  };

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [api, deployment.id]);

  const handleCreate = async () => {
    if (typeof api?.createAccessKey !== "function") return;
    if (!name.trim()) {
      setError("Enter a name for the access key.");
      return;
    }
    setPending(true);
    setError("");
    setNotice("");
    setMintedSecret(null);
    const input = { name: name.trim() };
    const { answer, error: failed } = await makeKey({
      input,
      send: (asked, idempotencyKey) =>
        api.createAccessKey(deployment.id, asked, { idempotencyKey }),
      rows: keys,
      read: load,
      like: (row) => row.name === input.name,
    });
    if (failed) {
      setError(failed);
    } else {
      setName("");
      if (answer?.secret) {
        setMintedSecret({
          label: answer.key?.name || "New access key",
          value: answer.secret,
        });
        setNotice(
          "Access key created. Copy the secret now; it is shown only once.",
        );
      }
      if (answer) await load();
      // A repeat is answered without the secret: it was in the lost answer only.
      const isLost = "but its secret did not reach this page and is not shown again.";
      if (!answer)
        setError(
          `There is now an access key "${input.name}", ${isLost} If nobody else made it, it is yours: rotate it to get a new secret.`,
        );
      else if (!answer.secret)
        setError(
          `The access key "${input.name}" was made, ${isLost} Rotate it to get a new one.`,
        );
      onUpdated?.();
    }
    setPending(false);
  };

  /**
   * What became of a rotation whose secret did not arrive. Reads the keys again;
   * once they show a new secret, the next rotation is a new wish.
   */
  const rotationWords = async (keyRow, reason) => {
    const row = (await load())?.find(({ id }) => id === keyRow.id);
    const again = "Trying again on this page does not make a second one.";
    if (reason && !row)
      return `${reason} The key may have a new secret all the same. ${again}`;
    if (reason && row.rotatedAt === keyRow.rotatedAt)
      return `${reason} The key has no new secret so far. ${again}`;
    rotations.current.delete(keyRow.id);
    const until = row?.previousSecretExpiresAt;
    const old =
      Date.parse(until) > Date.now()
        ? ` Programs can go on with the one they had until ${absoluteTime(until)}; it stops at once when you rotate.`
        : "";
    return `"${keyRow.name}" has a new secret, but it did not reach this page and is not shown again. If nobody else made it, rotate the key again to get one.${old}`;
  };

  const handleRotate = async (keyRow) => {
    if (typeof api?.rotateAccessKey !== "function") return;
    setPending(true);
    setError("");
    setNotice("");
    setMintedSecret(null);
    const earlier = rotations.current.get(keyRow.id);
    const idempotencyKey = earlier ?? newIdempotencyKey("ak-rotate");
    rotations.current.set(keyRow.id, idempotencyKey);
    try {
      const res = await api.rotateAccessKey(deployment.id, keyRow.id, {
        idempotencyKey,
      });
      if (res?.secret) {
        rotations.current.delete(keyRow.id);
        setMintedSecret({ label: `${keyRow.name} (rotated)`, value: res.secret });
        setNotice(`Rotated access key "${keyRow.name}".`);
        await load();
      } else {
        // The answer to a repeat: the secret was in the lost one only.
        setError(await rotationWords(keyRow, ""));
      }
      onUpdated?.();
    } catch (err) {
      const reason = errorText(err, "Failed to rotate access key.");
      const isOpen = isUncertain(err) && !isNotSent(err);
      if (!isOpen && !earlier) rotations.current.delete(keyRow.id);
      setError(isOpen ? await rotationWords(keyRow, reason) : reason);
    } finally {
      setPending(false);
    }
  };

  const handleRevoke = async (keyRow) => {
    if (typeof api?.revokeAccessKey !== "function") return;
    setPending(true);
    setError("");
    setNotice("");
    try {
      await api.revokeAccessKey(deployment.id, keyRow.id, {
        idempotencyKey: newIdempotencyKey("ak-revoke"),
      });
      setNotice(`Revoked access key "${keyRow.name}".`);
      await load();
      onUpdated?.();
    } catch (err) {
      setError(errorText(err, "Failed to revoke access key."));
    } finally {
      setPending(false);
    }
  };

  return (
    <SettingsCard
      title="Named access keys"
      description="Create up to 20 named bearer keys per deployment with individual rotation and revocation."
      testId="settings-access-keys"
    >
      {restartRequired ? (
        <Alert severity="warning" variant="outlined">
          Restart the live revision so running replicas pick up the latest key changes.
        </Alert>
      ) : null}
      {mintedSecret ? (
        <CopyableValue
          label={`Secret for ${mintedSecret.label} (shown once)`}
          value={mintedSecret.value}
          testId="access-key-secret-reveal"
          secret
        />
      ) : null}
      {unavailable ? (
        <Typography typography="s2" color="text.secondary">
          Named access keys are not enabled on this server.
        </Typography>
      ) : keys === undefined ? (
        <Typography typography="s2" color="text.secondary">
          Loading access keys…
        </Typography>
      ) : (
        <>
          {keys?.length === 0 ? (
            <Typography typography="s2" color="text.secondary">
              No named access keys created yet.
            </Typography>
          ) : (
            <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
              {(keys ?? []).map((k) => (
                <Box
                  key={k.id}
                  data-testid={`access-key-row-${k.id}`}
                  sx={{
                    p: 1.25,
                    border: "1px solid",
                    borderColor: "divider",
                    borderRadius: 1,
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    gap: 1.5,
                    flexWrap: "wrap",
                  }}
                >
                  <Box>
                    <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }}>
                      <Typography typography="s2" fontWeight={600}>
                        {k.name}
                      </Typography>
                      {k.prefix ? (
                        <Chip
                          size="small"
                          variant="outlined"
                          label={k.prefix}
                        />
                      ) : null}
                    </Box>
                    <Typography typography="s3" color="text.secondary" sx={{ mt: 0.25 }}>
                      {k.lastUsedAt
                        ? `Last used ${absoluteTime(k.lastUsedAt)}`
                        : "Never used"}
                      {k.previousSecretExpiresAt
                        ? ` · Previous key valid until ${absoluteTime(k.previousSecretExpiresAt)}`
                        : ""}
                    </Typography>
                  </Box>
                  {canManage ? (
                    <Box sx={{ display: "flex", gap: 1 }}>
                      <DangerButton
                        title={`Make a new secret for ${k.name}?`}
                        description={`Programs that use the current secret can call ${deployment.name} for 24 more hours. Give them the new one before then.${
                          Date.parse(k.previousSecretExpiresAt) > Date.now()
                            ? " The secret from before, which still works now, stops at once."
                            : ""
                        }`}
                        color="inherit"
                        disabled={pending}
                        onConfirm={() => handleRotate(k)}
                        testId={`access-key-rotate-${k.id}`}
                      >
                        Rotate
                      </DangerButton>
                      <DangerButton
                        title={`Revoke the access key ${k.name}?`}
                        description={`Programs that use it can no longer call ${deployment.name}. A revoked key cannot be used again.`}
                        disabled={pending}
                        onConfirm={() => handleRevoke(k)}
                        testId={`access-key-revoke-${k.id}`}
                      >
                        Revoke
                      </DangerButton>
                    </Box>
                  ) : null}
                </Box>
              ))}
            </Box>
          )}
          {canManage ? (
            <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap", alignItems: "center" }}>
              <TextField
                size="small"
                label="Key name"
                placeholder="production-backend"
                value={name}
                onChange={(e) => setName(e.target.value)}
                disabled={pending}
                inputProps={{ maxLength: 64, "data-testid": "access-key-name-input" }}
              />
              <Button
                size="small"
                variant="contained"
                disabled={pending}
                onClick={handleCreate}
                data-testid="access-key-create-btn"
              >
                {pending ? "Creating…" : "Create access key"}
              </Button>
            </Box>
          ) : null}
        </>
      )}
      <FeedbackBanners error={error} notice={notice} testIdPrefix="access-keys" />
    </SettingsCard>
  );
}

AccessKeysCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onUpdated: PropTypes.func,
};

/**
 * After a new access token the one from before can work for a while longer.
 * A new token itself is made with the button further down the page.
 */
function EarlierTokenCard({ deployment, canManage }) {
  const { id, name } = deployment;
  const { enqueueSnackbar } = useSnackbar();
  const reasonId = useId();
  const stop = useDeploymentMutation((api) => api.stopPreviousToken(id), {
    // The card goes away with the token.
    onSuccess: () =>
      enqueueSnackbar("The access token from before no longer works", {
        variant: "success",
      }),
  });
  const until = Date.parse(deployment.previousTokenExpiresAt);
  if (isHostOnly(deployment) || !(until > Date.now())) return null;
  // Until the restart with the new token is live, this one is still the current
  // one and the server refuses to stop it. Any other change is no hindrance.
  const { operation } = deployment;
  const restarting =
    operation?.action === "token_rotation" && operation.status === "deploying";
  const hold = holdOf(deployment)?.kind;
  let reason = "";
  if (hold === "deleting") reason = manageAction(deployment, "delete").reason;
  else if (restarting)
    reason =
      "The agent is restarting with the new token. You can stop this one as soon as the new one works.";

  return (
    <SettingsCard
      title="Access token from before"
      // No token works while the agent answers no calls.
      description={`It ${hold ? "is valid" : "still works"} until ${absoluteTime(deployment.previousTokenExpiresAt)}, next to the current one. Stop it earlier once every program uses the current one.`}
      testId="settings-earlier-token"
    >
      {canManage && (
        <Box>
          <DangerButton
            title="Stop the access token from before?"
            description={`Programs that still use it can no longer call ${name}. The current token goes on working.`}
            disabled={Boolean(reason) || stop.isPending}
            describedBy={reason ? reasonId : undefined}
            onConfirm={() => stop.mutate()}
            testId="earlier-token-stop"
          >
            Stop it now
          </DangerButton>
          {reason ? (
            <Typography
              id={reasonId}
              typography="s2"
              color="text.secondary"
              sx={{ mt: 1 }}
            >
              {reason}
            </Typography>
          ) : null}
        </Box>
      )}
      <FeedbackBanners
        error={stop.error ? errorText(stop.error) : ""}
        testIdPrefix="earlier-token"
      />
    </SettingsCard>
  );
}

EarlierTokenCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
};

function ApiIntegrationsGuideCard({ deployment }) {
  const example = callExample(deployment);
  const isServing = servingRevision(deployment) !== null;

  if (!example) {
    return (
      <SettingsCard
        title="API, MCP & A2A endpoints"
        description="Endpoint call examples appear once a revision is live with a reachable URL."
        testId="settings-api-guides"
      >
        <Typography typography="s2" color="text.secondary">
          No live endpoint URL yet.
        </Typography>
      </SettingsCard>
    );
  }

  return (
    <SettingsCard
      title="API, MCP, A2A & Prometheus scrape"
      description={
        isHostOnly(deployment)
          ? "Authenticate every request with the deployment access token."
          : "Authenticate every request with a named access key or the deployment access token."
      }
      testId="settings-api-guides"
    >
      <Typography typography="s2" color="text.secondary">
        {isServing
          ? callWords(deployment)
          : "It answers no calls now. An example call shows here while it runs."}
      </Typography>
      {isServing ? (
        <CopyableValue label="Example call" value={example.curl} />
      ) : null}
      <CopyableValue label="MCP server endpoint" value={example.mcp} />
      {example.cards.map(({ name, url }) => (
        <CopyableValue key={name} label={`A2A agent card of ${name}`} value={url} />
      ))}
      <CopyableValue label="Prometheus scrape endpoint" value={example.metrics} />
    </SettingsCard>
  );
}

ApiIntegrationsGuideCard.propTypes = {
  deployment: PropTypes.object.isRequired,
};

function MetricsPushCard({ deployment, canManage }) {
  const api = useDeploymentsApi();
  const [view, setView] = useState(null);
  const [tries, readAgain] = useReducer((n) => n + 1, 0);
  const [url, setUrl] = useState("");
  const [headerName, setHeaderName] = useState("Authorization");
  const [token, setToken] = useState("");
  const [unavailable, setUnavailable] = useState(false);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    let cancelled = false;
    if (typeof api?.getMetricsPush !== "function") return undefined;
    setError("");
    api
      .getMetricsPush(deployment.id)
      .then((res) => {
        if (cancelled) return;
        setView(res ?? {});
        setUrl(res?.url || "");
        setHeaderName(res?.headerName || "Authorization");
      })
      .catch((err) => {
        if (cancelled) return;
        if (isFeatureUnavailable(err)) setUnavailable(true);
        else setError(errorText(err, "Failed to load metrics push settings."));
      });
    return () => {
      cancelled = true;
    };
  }, [api, deployment.id, tries]);

  const handleSave = async () => {
    if (typeof api?.updateMetricsPush !== "function") return;
    if (!url.trim()) {
      setError("Enter a remote metrics collector URL.");
      return;
    }
    setPending(true);
    setError("");
    setNotice("");
    try {
      const updated = await api.updateMetricsPush(deployment.id, {
        url: url.trim(),
        headerName: headerName.trim() || undefined,
        token: token.trim() || undefined,
      });
      setView(updated);
      setToken("");
      setNotice("Metrics push destination saved.");
    } catch (err) {
      // Such a server says so only now, and no other try helps.
      if (err?.code === "metrics_push_unavailable" && !view?.enabled) {
        setToken("");
        setUnavailable(true);
        return;
      }
      setError(errorText(err, "Failed to save metrics push settings."));
    } finally {
      setPending(false);
    }
  };

  const handleDisable = async () => {
    if (typeof api?.deleteMetricsPush !== "function") return;
    setPending(true);
    setError("");
    setNotice("");
    try {
      const updated = await api.deleteMetricsPush(deployment.id);
      setView(updated);
      setUrl("");
      setToken("");
      setNotice("Metrics push turned off and stored token revoked.");
    } catch (err) {
      setError(errorText(err, "Failed to turn off metrics push."));
    } finally {
      setPending(false);
    }
  };

  return (
    <SettingsCard
      title="Metrics push"
      description="Push deployment runtime metrics to an external Prometheus/OTLP collector. Auth tokens are stored in the vault and never returned."
      testId="settings-metrics-push"
    >
      {unavailable ? (
        <Typography typography="s2" color="text.secondary" role="status">
          Metrics push is not available on this server.
        </Typography>
      ) : !view ? (
        <Unread error={error} />
      ) : (
        <>
          {view?.enabled ? (
            <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap", alignItems: "center" }}>
              <Chip size="small" color="success" variant="outlined" label="Enabled" />
              {view.tokenSet ? (
                <Chip size="small" variant="outlined" label="Token stored" />
              ) : null}
              {view.lastStatus ? (
                <Chip
                  size="small"
                  variant="outlined"
                  label={`Last push: ${view.lastStatus}`}
                />
              ) : null}
            </Box>
          ) : null}
          <TextField
            size="small"
            label="Collector URL"
            placeholder="https://metrics.example.com/api/v1/write"
            value={url}
            onChange={(e) => setUrl(e.target.value)}
            disabled={!canManage || pending}
            inputProps={{
              "data-testid": "metrics-push-url",
              style: { fontFamily: MONO_FONT },
            }}
          />
          <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap" }}>
            <TextField
              size="small"
              label="Auth header name"
              value={headerName}
              onChange={(e) => setHeaderName(e.target.value)}
              disabled={!canManage || pending}
              inputProps={{ "data-testid": "metrics-push-header" }}
            />
            <TextField
              size="small"
              type="password"
              label={
                view?.tokenSet
                  ? "New token (leave empty to keep existing for same URL)"
                  : "Auth token"
              }
              value={token}
              onChange={(e) => setToken(e.target.value)}
              disabled={!canManage || pending}
              inputProps={{ "data-testid": "metrics-push-token" }}
            />
          </Box>
          {canManage ? (
            <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap" }}>
              <Button
                size="small"
                variant="contained"
                disabled={pending}
                onClick={handleSave}
                data-testid="metrics-push-save"
              >
                {pending ? "Saving…" : "Save metrics push"}
              </Button>
              {view?.enabled ? (
                <DangerButton
                  title="Turn off metrics push?"
                  description="The collector gets no more metrics, and the stored token is deleted. To turn it on again you need the token."
                  disabled={pending}
                  onConfirm={handleDisable}
                  testId="metrics-push-disable"
                >
                  Turn off
                </DangerButton>
              ) : null}
            </Box>
          ) : null}
        </>
      )}
      <FeedbackBanners
        error={error}
        notice={notice}
        onRefresh={view ? undefined : readAgain}
        testIdPrefix="metrics-push"
      />
    </SettingsCard>
  );
}

MetricsPushCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
};

export default function AccessApiSettingsSection({
  deployment,
  canManage,
  onUpdated,
}) {
  return (
    <Box
      data-testid="settings-section-access"
      sx={{ display: "flex", flexDirection: "column", gap: 2 }}
    >
      {!canManage ? <RoleReadOnlyNotice verb="manage access keys or tokens" /> : null}
      <AccessKeysCard
        deployment={deployment}
        canManage={canManage}
        onUpdated={onUpdated}
      />
      <EarlierTokenCard deployment={deployment} canManage={canManage} />
      <ApiIntegrationsGuideCard deployment={deployment} />
      <MetricsPushCard deployment={deployment} canManage={canManage} />
    </Box>
  );
}

AccessApiSettingsSection.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onUpdated: PropTypes.func,
};
