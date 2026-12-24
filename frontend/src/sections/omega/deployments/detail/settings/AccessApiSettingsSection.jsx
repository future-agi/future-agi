import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Checkbox from "@mui/material/Checkbox";
import Chip from "@mui/material/Chip";
import FormControlLabel from "@mui/material/FormControlLabel";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import { useDeploymentsApi } from "../../api/DeploymentsApiContext";
import { newIdempotencyKey } from "../../api/idempotency";
import AccessTokenNotice from "../../components/AccessTokenNotice";
import { isBusy } from "../../lib/format";
import {
  CopyableValue,
  DangerButton,
  FeedbackBanners,
  MONO_FONT,
  RoleReadOnlyNotice,
  SettingsCard,
  errorText,
  isFeatureUnavailable,
} from "./SettingsPrimitives";

function AccessKeysCard({ deployment, canManage, onUpdated }) {
  const api = useDeploymentsApi();
  const [keys, setKeys] = useState([]);
  const [restartRequired, setRestartRequired] = useState(false);
  const [loading, setLoading] = useState(false);
  const [unavailable, setUnavailable] = useState(false);
  const [name, setName] = useState("");
  const [mintedSecret, setMintedSecret] = useState(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const load = async () => {
    if (typeof api?.listAccessKeys !== "function") return;
    setLoading(true);
    try {
      const res = await api.listAccessKeys(deployment.id);
      setKeys(Array.isArray(res?.keys) ? res.keys : []);
      setRestartRequired(res?.restartRequired === true);
      setUnavailable(false);
    } catch (err) {
      if (isFeatureUnavailable(err)) setUnavailable(true);
      else setError(errorText(err, "Failed to load access keys."));
    } finally {
      setLoading(false);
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
    try {
      const res = await api.createAccessKey(
        deployment.id,
        { name: name.trim() },
        { idempotencyKey: newIdempotencyKey("ak-create") },
      );
      setName("");
      if (res?.secret) {
        setMintedSecret({ label: res.key?.name || "New access key", value: res.secret });
      }
      setNotice("Access key created. Copy the secret now; it is shown only once.");
      await load();
      onUpdated?.();
    } catch (err) {
      setError(errorText(err, "Failed to create access key."));
    } finally {
      setPending(false);
    }
  };

  const handleRotate = async (keyRow) => {
    if (typeof api?.rotateAccessKey !== "function") return;
    setPending(true);
    setError("");
    setNotice("");
    setMintedSecret(null);
    try {
      const res = await api.rotateAccessKey(deployment.id, keyRow.id, {
        idempotencyKey: newIdempotencyKey("ak-rotate"),
      });
      if (res?.secret) {
        setMintedSecret({ label: `${keyRow.name} (rotated)`, value: res.secret });
      }
      setNotice(`Rotated access key "${keyRow.name}".`);
      await load();
      onUpdated?.();
    } catch (err) {
      setError(errorText(err, "Failed to rotate access key."));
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
      ) : loading ? (
        <Typography typography="s2" color="text.secondary">
          Loading access keys…
        </Typography>
      ) : (
        <>
          {keys.length === 0 ? (
            <Typography typography="s2" color="text.secondary">
              No named access keys created yet.
            </Typography>
          ) : (
            <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
              {keys.map((k) => (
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
                        ? `Last used ${k.lastUsedAt}`
                        : "Never used"}
                      {k.previousSecretExpiresAt
                        ? ` · Previous key valid until ${k.previousSecretExpiresAt}`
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

function LegacyAccessTokenCard({ deployment, canManage, onUpdated }) {
  const api = useDeploymentsApi();
  const [revokeImmediately, setRevokeImmediately] = useState(false);
  const [mintedToken, setMintedToken] = useState(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const previousUntil = deployment.previousTokenExpiresAt || null;

  const handleRotate = async () => {
    const fn =
      typeof api?.rotateTokenWithOverlap === "function"
        ? api.rotateTokenWithOverlap
        : api?.rotateToken;
    if (typeof fn !== "function") return;
    setPending(true);
    setError("");
    setNotice("");
    setMintedToken(null);
    try {
      const updated =
        fn === api.rotateTokenWithOverlap
          ? await api.rotateTokenWithOverlap(
              deployment.id,
              revokeImmediately ? { overlapSeconds: 0 } : {},
              { idempotencyKey: newIdempotencyKey("token") },
            )
          : await api.rotateToken(deployment.id, {
              idempotencyKey: newIdempotencyKey("token"),
            });
      if (updated?.accessToken) setMintedToken(updated.accessToken);
      setNotice(
        revokeImmediately
          ? "Access token rotated and previous token revoked immediately."
          : "Access token rotated with a 24-hour overlap window for the previous token.",
      );
      onUpdated?.(updated);
    } catch (err) {
      setError(errorText(err, "Failed to rotate access token."));
    } finally {
      setPending(false);
    }
  };

  const handleStopPrevious = async () => {
    if (typeof api?.stopPreviousToken !== "function") return;
    setPending(true);
    setError("");
    setNotice("");
    try {
      const updated = await api.stopPreviousToken(deployment.id);
      setNotice("Previous access token revoked immediately.");
      onUpdated?.(updated);
    } catch (err) {
      setError(errorText(err, "Failed to revoke previous access token."));
    } finally {
      setPending(false);
    }
  };

  return (
    <SettingsCard
      title="Deployment access token"
      description="Primary bearer token minted for this deployment. Rotate with a 24-hour grace overlap or revoke immediately."
      testId="settings-legacy-access-token"
    >
      <AccessTokenNotice id={deployment.id} />
      {mintedToken ? (
        <CopyableValue
          label="New access token (shown once)"
          value={mintedToken}
          testId="legacy-token-reveal"
          secret
        />
      ) : null}
      {previousUntil ? (
        <Alert severity="info" variant="outlined">
          A previously rotated token remains active until {previousUntil}.
        </Alert>
      ) : null}
      {canManage ? (
        <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
          <FormControlLabel
            control={
              <Checkbox
                size="small"
                checked={revokeImmediately}
                disabled={pending}
                onChange={(e) => setRevokeImmediately(e.target.checked)}
                inputProps={{ "data-testid": "token-revoke-immediately" }}
              />
            }
            label="Revoke previous token immediately (no 24-hour overlap)"
          />
          <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap" }}>
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled={pending || isBusy(deployment.status)}
              onClick={handleRotate}
              data-testid="legacy-token-rotate-btn"
            >
              {pending ? "Rotating…" : "Rotate access token"}
            </Button>
            {previousUntil ? (
              <DangerButton
                title="Stop the previous token now?"
                description={`Programs that still use it can no longer call ${deployment.name}. The new token goes on working.`}
                disabled={pending}
                onConfirm={handleStopPrevious}
                testId="legacy-token-stop-previous-btn"
              >
                Stop previous token now
              </DangerButton>
            ) : null}
          </Box>
        </Box>
      ) : null}
      <FeedbackBanners error={error} notice={notice} testIdPrefix="legacy-token" />
    </SettingsCard>
  );
}

LegacyAccessTokenCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onUpdated: PropTypes.func,
};

function ApiIntegrationsGuideCard({ deployment }) {
  const base =
    typeof deployment.url === "string" && /^https?:\/\//i.test(deployment.url)
      ? deployment.url.replace(/\/+$/, "")
      : "";

  if (!base) {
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

  const curlExample = `curl -X POST "${base}/invoke" -H "Authorization: Bearer <ACCESS_KEY>" -H "Content-Type: application/json" -d '{"input":"Hello"}'`;
  const mcpUrl = `${base}/mcp`;
  const a2aCardUrl = `${base}/.well-known/agent.json`;
  const scrapeUrl = `${base}/metrics`;

  return (
    <SettingsCard
      title="API, MCP, A2A & Prometheus scrape"
      description="Authenticate every request with a named access key or the deployment access token."
      testId="settings-api-guides"
    >
      <CopyableValue label="HTTP invoke example" value={curlExample} />
      <CopyableValue label="MCP server endpoint" value={mcpUrl} />
      <CopyableValue label="A2A agent card" value={a2aCardUrl} />
      <CopyableValue label="Prometheus scrape endpoint" value={scrapeUrl} />
    </SettingsCard>
  );
}

ApiIntegrationsGuideCard.propTypes = {
  deployment: PropTypes.object.isRequired,
};

function MetricsPushCard({ deployment, canManage }) {
  const api = useDeploymentsApi();
  const [view, setView] = useState(null);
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
    api
      .getMetricsPush(deployment.id)
      .then((res) => {
        if (cancelled) return;
        setView(res);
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
  }, [api, deployment.id]);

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
        <Typography typography="s2" color="text.secondary">
          Metrics push is not available for this workspace.
        </Typography>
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
      <FeedbackBanners error={error} notice={notice} testIdPrefix="metrics-push" />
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
      <LegacyAccessTokenCard
        deployment={deployment}
        canManage={canManage}
        onUpdated={onUpdated}
      />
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
