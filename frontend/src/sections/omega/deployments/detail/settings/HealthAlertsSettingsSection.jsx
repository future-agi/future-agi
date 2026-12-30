import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import FormControlLabel from "@mui/material/FormControlLabel";
import MenuItem from "@mui/material/MenuItem";
import Switch from "@mui/material/Switch";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import { useDeploymentsApi } from "../../api/DeploymentsApiContext";
import {
  ALERT_EVENT_KINDS,
  ALERT_METRICS,
  ALERT_WINDOWS,
  isValidHealthPath,
  isValidPublicKeyPem,
} from "../../api/deploymentSettingsApi";
import { newIdempotencyKey } from "../../api/idempotency";
import { useDeploymentLimits } from "../../lib/useDeploymentLimits";
import {
  DangerButton,
  FeedbackBanners,
  MONO_FONT,
  RoleReadOnlyNotice,
  SettingsCard,
  errorText,
  hasFields,
  isFeatureUnavailable,
  metadataVersionOf,
  sameSet,
} from "./SettingsPrimitives";
import { useMake } from "./useMake";

/** The app shows whether a metric is over its limit; an event leaves no mark. */
const noMessage = (kind) =>
  kind === "event" ? "No message" : "No message, only shown in the app";

/** Whom an alert tells; the server sends a message only to the rule's own target. */
const toldBy = (rule, targets) => {
  const id = rule.notificationSubscriptionId;
  if (!id) return "sends no message";
  const target = (targets ?? []).find((row) => row.id === id);
  if (target) return `to ${target.name}`;
  // The list has the reader's own, and only those that can be sent to.
  return targets
    ? "to a webhook subscription that is not in your list: a colleague's, or one that is switched off"
    : "to a webhook subscription";
};

/** Why nobody can be chosen for a new alert; "" when somebody can. */
function noTargetWords(targets, kind) {
  if (targets === null)
    return "Your webhook subscriptions could not be read, so a new alert would send no message. Reload the page to choose one.";
  if (targets?.length !== 0) return "";
  const shown = kind === "event" ? "" : ", it is only shown in the app";
  return `A new alert sends no message${shown}: you have no webhook subscription that is active and has a signing secret.`;
}

/** What an alert is called, in its row and in the question before it goes. */
const alertName = (rule) =>
  rule.kind === "event"
    ? `Lifecycle: ${(rule.events || []).join(", ")}`
    : `${rule.metric} > ${rule.threshold} (${rule.windowMinutes}m)`;

/** Whether a rule of the list is what was asked for. */
const isAlertLike = (input) => (rule) =>
  (rule.notificationSubscriptionId ?? null) ===
    (input.notificationSubscriptionId ?? null) &&
  (input.kind === "event"
    ? rule.kind === "event" && sameSet(rule.events, input.events)
    : rule.kind !== "event" &&
      hasFields(rule, input, [
        "metric",
        "threshold",
        "windowMinutes",
        "minCalls",
      ]));

/** What the server checks when a policy says nothing about it. */
const ALL_PACKAGES = "npm+os";

/** Why a policy was not saved; the server's own words are for its operator. */
const policyProblem = (error) =>
  error?.code === "os_mirror_not_configured"
    ? "This server has no data about faults in system packages, so Block deploy cannot cover them. Choose npm packages only under Packages checked, or ask the person who runs the server to add the data. Nothing was changed."
    : errorText(error, "Failed to update vulnerability gate policy.");

const sameCheck = (one, other) =>
  one.path === other.path &&
  one.intervalSeconds === other.intervalSeconds &&
  one.timeoutSeconds === other.timeoutSeconds;

/** What a server does without a setting, where it does not say it itself. */
const WITHOUT_SETTING = Object.freeze({
  path: "/health",
  intervalSeconds: 1,
  timeoutSeconds: 120,
});
/** The server gives every start this long, however short the setting is. */
const LEAST_START_SECONDS = 60;
/** The longest wait the server takes as a setting. */
const MOST_START_SECONDS = 1800;

const fieldsOf = (check) => ({
  path: check.path,
  intervalSeconds: String(check.intervalSeconds),
  timeoutSeconds: String(check.timeoutSeconds),
});

function HealthCheckCard({ deployment, canManage, onUpdated }) {
  const api = useDeploymentsApi();
  const { limits } = useDeploymentLimits();
  const existing = deployment.healthCheck || null;
  // What the server does without a setting. Its wait is its own limit too: no
  // setting makes it longer. An older server says neither.
  const said = limits.healthCheck;
  const initial = said ?? WITHOUT_SETTING;
  const least = Math.min(LEAST_START_SECONDS, initial.timeoutSeconds);
  const most = said
    ? Math.min(MOST_START_SECONDS, said.timeoutSeconds)
    : MOST_START_SECONDS;
  const range = least === most ? `${least}s` : `${least}–${most}s`;
  const shown = existing ?? initial;
  // Only what a person typed is kept. Untouched, the fields show the setting,
  // or what the server does without one, whenever that arrives.
  const [typed, setTyped] = useState(null);
  const fields = typed ?? fieldsOf(shown);
  const { path, intervalSeconds, timeoutSeconds } = fields;
  const type = (name) => (e) =>
    setTyped({ ...fields, [name]: e.target.value });
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  // Another setting was saved, here or by somebody else: it is shown.
  useEffect(() => {
    setTyped(null);
  }, [
    existing?.path,
    existing?.intervalSeconds,
    existing?.timeoutSeconds,
    deployment.id,
  ]);

  const refuse = (reason) => {
    setNotice("");
    setError(reason);
  };

  const handleSave = async (reset = false) => {
    if (typeof api?.updateHealthCheck !== "function") return;
    let healthCheck = null;
    if (!reset) {
      const iv = Number(intervalSeconds);
      const to = Number(timeoutSeconds);
      if (!isValidHealthPath(path.trim())) {
        refuse(
          "Health path must be a relative path starting with / (no query or .. segments).",
        );
        return;
      }
      if (
        !Number.isSafeInteger(iv) ||
        iv < 1 ||
        iv > 60 ||
        !Number.isSafeInteger(to) ||
        to < least
      ) {
        refuse(
          `Interval must be 1–60s, and the longest wait for a start ${range}: an agent that is ended before it can be up never comes up.`,
        );
        return;
      }
      // A longer wait that is saved already may stay: it does no harm.
      if (to > most && to !== existing?.timeoutSeconds) {
        refuse(
          `The longest wait for a start is ${most} seconds${said ? " on this server" : ""}.`,
        );
        return;
      }
      healthCheck = {
        path: path.trim(),
        intervalSeconds: iv,
        timeoutSeconds: to,
      };
      // These hold already, so saving them must change nothing.
      if (!existing && sameCheck(healthCheck, initial)) {
        setError("");
        setNotice(
          said
            ? "Nothing to save: these values hold already."
            : "These are the usual values; nothing was saved.",
        );
        return;
      }
    }
    setSaving(true);
    setError("");
    setNotice("");
    try {
      await api.updateHealthCheck(
        deployment.id,
        { healthCheck },
        { idempotencyKey: newIdempotencyKey("healthchk") },
      );
      setNotice(
        reset
          ? "Health check reset to platform defaults."
          : "Health check configuration saved.",
      );
      onUpdated?.();
    } catch (err) {
      setError(errorText(err, "Failed to save health check settings."));
    } finally {
      setSaving(false);
    }
  };

  return (
    <SettingsCard
      title="Health check probe"
      description="How a start is checked, for a new version, a restart and an agent that wakes up: the path that must answer, how often it is asked, and how long the whole start may take."
      testId="settings-health-check"
    >
      <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap" }}>
        <TextField
          size="small"
          label="Path"
          value={path}
          onChange={type("path")}
          disabled={!canManage || saving}
          inputProps={{
            "data-testid": "health-check-path",
            style: { fontFamily: MONO_FONT },
          }}
        />
        <TextField
          size="small"
          type="number"
          label="Interval (1–60s)"
          value={intervalSeconds}
          onChange={type("intervalSeconds")}
          disabled={!canManage || saving}
          inputProps={{ min: 1, max: 60, "data-testid": "health-check-interval" }}
        />
        <TextField
          size="small"
          type="number"
          label={`Longest wait for a start (${range})`}
          value={timeoutSeconds}
          onChange={type("timeoutSeconds")}
          disabled={!canManage || saving}
          inputProps={{
            min: least,
            max: most,
            "data-testid": "health-check-timeout",
          }}
          sx={{ minWidth: 260 }}
        />
      </Box>
      <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap" }}>
        <Button
          size="small"
          variant="contained"
          disabled={!canManage || saving}
          onClick={() => handleSave(false)}
          data-testid="health-check-save"
        >
          {saving ? "Saving…" : "Save health check"}
        </Button>
        {existing ? (
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            disabled={!canManage || saving}
            onClick={() => handleSave(true)}
            data-testid="health-check-reset"
          >
            Reset to defaults
          </Button>
        ) : null}
      </Box>
      {existing && existing.timeoutSeconds < least && (
        <Typography
          typography="s2"
          color="text.secondary"
          data-testid="health-check-short"
        >
          The saved wait of {existing.timeoutSeconds} seconds is too short for a
          start.{" "}
          {said
            ? `This server waits ${least} seconds all the same.`
            : "A new version, and an agent that wakes up, may fail with it."}{" "}
          Raise it, or reset to the defaults.
        </Typography>
      )}
      {existing && existing.timeoutSeconds > most && (
        <Typography
          typography="s2"
          color="text.secondary"
          data-testid="health-check-long"
        >
          This server waits {most} seconds at most, also with the saved{" "}
          {existing.timeoutSeconds}.
        </Typography>
      )}
      <FeedbackBanners error={error} notice={notice} testIdPrefix="health-check" />
    </SettingsCard>
  );
}

HealthCheckCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onUpdated: PropTypes.func,
};

function AutoRollbackCard({ deployment, canManage, onUpdated }) {
  const api = useDeploymentsApi();
  const existing = deployment.autoRollback || null;
  const [enabled, setEnabled] = useState(Boolean(existing?.enabled));
  const [unhealthySecs, setUnhealthySecs] = useState(
    String(existing?.unhealthyForSeconds ?? 300),
  );
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    const cur = deployment.autoRollback || null;
    setEnabled(Boolean(cur?.enabled));
    setUnhealthySecs(String(cur?.unhealthyForSeconds ?? 300));
  }, [deployment.autoRollback, deployment.id]);

  const handleSave = async () => {
    if (typeof api?.updateAutoRollback !== "function") return;
    const secs = Number(unhealthySecs);
    if (enabled && (!Number.isSafeInteger(secs) || secs < 60 || secs > 1800)) {
      setNotice("");
      setError("Unhealthy duration must be an integer between 60 and 1800 seconds.");
      return;
    }
    setSaving(true);
    setError("");
    setNotice("");
    try {
      const updated = await api.updateAutoRollback(
        deployment.id,
        {
          expectedVersion: metadataVersionOf(deployment),
          autoRollback: enabled
            ? { enabled: true, unhealthyForSeconds: secs }
            : null,
        },
        { idempotencyKey: newIdempotencyKey("autorollback") },
      );
      setNotice(
        enabled
          ? `Automatic rollback enabled after ${secs}s unhealthy.`
          : "Automatic rollback turned off.",
      );
      onUpdated?.(updated);
    } catch (err) {
      setError(errorText(err, "Failed to update automatic rollback."));
    } finally {
      setSaving(false);
    }
  };

  return (
    <SettingsCard
      title="Automatic rollback"
      description="Automatically revert to the previous healthy revision if the live revision stays unhealthy."
      testId="settings-auto-rollback"
    >
      <FormControlLabel
        control={
          <Switch
            checked={enabled}
            disabled={!canManage || saving}
            onChange={(e) => setEnabled(e.target.checked)}
            inputProps={{ "data-testid": "auto-rollback-toggle" }}
          />
        }
        label="Enable automatic rollback on prolonged health failures"
      />
      {enabled ? (
        <TextField
          size="small"
          type="number"
          label="Unhealthy duration (60–1800 seconds)"
          value={unhealthySecs}
          onChange={(e) => setUnhealthySecs(e.target.value)}
          disabled={!canManage || saving}
          inputProps={{ min: 60, max: 1800, "data-testid": "auto-rollback-seconds" }}
          helperText="Counts while no copy of the version answers. Without a public address the first copy alone counts."
          sx={{ maxWidth: 260 }}
        />
      ) : null}
      <Box>
        <Button
          size="small"
          variant="contained"
          disabled={!canManage || saving}
          onClick={handleSave}
          data-testid="auto-rollback-save"
        >
          {saving ? "Saving…" : "Save automatic rollback"}
        </Button>
      </Box>
      <FeedbackBanners error={error} notice={notice} testIdPrefix="auto-rollback" />
    </SettingsCard>
  );
}

AutoRollbackCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onUpdated: PropTypes.func,
};

function VerifiedImagesAndVulnCard({ deployment, canManage, onUpdated }) {
  const api = useDeploymentsApi();
  const [verifyMode, setVerifyMode] = useState(
    deployment.requireVerifiedImages || "off",
  );
  const existingKeys = Array.isArray(deployment.imageSigningKeys)
    ? deployment.imageSigningKeys
    : [];
  const [newKeyPem, setNewKeyPem] = useState("");
  const vuln = deployment.vulnerabilityPolicy || {};
  const [vulnMode, setVulnMode] = useState(vuln.mode || "warn");
  const [minSeverity, setMinSeverity] = useState(vuln.minSeverity || "HIGH");
  const [osNotCollected, setOsNotCollected] = useState(
    vuln.osNotCollected || "block",
  );
  const [unknownSeverity, setUnknownSeverity] = useState(
    vuln.unknownSeverity || "warn",
  );
  const [coverage, setCoverage] = useState(vuln.coverage || ALL_PACKAGES);
  const [waiverAdvisory, setWaiverAdvisory] = useState("");
  const [waiverPkg, setWaiverPkg] = useState("");
  const [waiverExpires, setWaiverExpires] = useState("");
  const [waiverReason, setWaiverReason] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    setVerifyMode(deployment.requireVerifiedImages || "off");
    const cur = deployment.vulnerabilityPolicy || {};
    setVulnMode(cur.mode || "warn");
    setMinSeverity(cur.minSeverity || "HIGH");
    setOsNotCollected(cur.osNotCollected || "block");
    setUnknownSeverity(cur.unknownSeverity || "warn");
    setCoverage(cur.coverage || ALL_PACKAGES);
  }, [
    deployment.id,
    deployment.requireVerifiedImages,
    deployment.vulnerabilityPolicy,
  ]);

  const handleSaveVerified = async () => {
    if (typeof api?.updateVerifiedImages !== "function") return;
    const trimmedPem = newKeyPem.trim();
    if (trimmedPem && !isValidPublicKeyPem(trimmedPem)) {
      setNotice("");
      setError("Signing key must be a valid PEM PUBLIC KEY block.");
      return;
    }
    setPending(true);
    setError("");
    setNotice("");
    try {
      const payload = {
        expectedVersion: metadataVersionOf(deployment),
        requireVerifiedImages: verifyMode,
        ...(trimmedPem
          ? {
              imageSigningKeys: [
                ...existingKeys.map((k) => ({ keep: k.keyId })),
                trimmedPem,
              ],
            }
          : {}),
      };
      const updated = await api.updateVerifiedImages(deployment.id, payload, {
        idempotencyKey: newIdempotencyKey("verified-img"),
      });
      setNewKeyPem("");
      setNotice("Image signature verification settings saved.");
      onUpdated?.(updated);
    } catch (err) {
      setError(errorText(err, "Failed to update image verification settings."));
    } finally {
      setPending(false);
    }
  };

  const handleSaveVulnPolicy = async () => {
    if (typeof api?.updateVulnerabilityPolicy !== "function") return;
    setPending(true);
    setError("");
    setNotice("");
    try {
      const updated = await api.updateVulnerabilityPolicy(
        deployment.id,
        {
          mode: vulnMode,
          minSeverity,
          maxMirrorAgeS: vuln.maxMirrorAgeS ?? 604_800,
          osNotCollected,
          unknownSeverity,
          // An older server does not know the word and refuses it.
          ...(vuln.coverage || coverage !== ALL_PACKAGES ? { coverage } : {}),
        },
        { idempotencyKey: newIdempotencyKey("vuln-policy") },
      );
      setNotice("Vulnerability gate policy saved.");
      onUpdated?.(updated);
    } catch (err) {
      setError(policyProblem(err));
    } finally {
      setPending(false);
    }
  };

  const handleAddWaiver = async () => {
    if (typeof api?.createVulnerabilityWaiver !== "function") return;
    if (!waiverAdvisory.trim() || !waiverPkg.trim() || !waiverExpires || !waiverReason.trim()) {
      setNotice("");
      setError("Advisory ID, package name, expiration date, and reason are required.");
      return;
    }
    setPending(true);
    setError("");
    setNotice("");
    try {
      const expiresIso = waiverExpires.includes("T")
        ? waiverExpires
        : `${waiverExpires}T23:59:59Z`;
      const updated = await api.createVulnerabilityWaiver(
        deployment.id,
        {
          advisory: waiverAdvisory.trim(),
          package: waiverPkg.trim(),
          expiresAt: expiresIso,
          reason: waiverReason.trim(),
        },
        { idempotencyKey: newIdempotencyKey("waiver-add") },
      );
      setWaiverAdvisory("");
      setWaiverPkg("");
      setWaiverExpires("");
      setWaiverReason("");
      setNotice("Vulnerability waiver added.");
      onUpdated?.(updated);
    } catch (err) {
      setError(errorText(err, "Failed to add vulnerability waiver."));
    } finally {
      setPending(false);
    }
  };

  const handleDeleteWaiver = async (waiverId) => {
    if (typeof api?.deleteVulnerabilityWaiver !== "function") return;
    setPending(true);
    setError("");
    setNotice("");
    try {
      const updated = await api.deleteVulnerabilityWaiver(deployment.id, waiverId);
      setNotice("Vulnerability waiver removed.");
      onUpdated?.(updated);
    } catch (err) {
      setError(errorText(err, "Failed to remove vulnerability waiver."));
    } finally {
      setPending(false);
    }
  };

  const waivers = Array.isArray(deployment.vulnerabilityWaivers)
    ? deployment.vulnerabilityWaivers
    : [];

  return (
    <SettingsCard
      title="Verified images & vulnerability gate"
      description="Require cryptographic image signatures and gate deployments against known package vulnerabilities."
      testId="settings-supply-chain"
    >
      <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
        <TextField
          select
          size="small"
          label="Require verified images"
          value={verifyMode}
          onChange={(e) => setVerifyMode(e.target.value)}
          disabled={!canManage || pending}
          inputProps={{ "data-testid": "verified-images-mode" }}
          sx={{ maxWidth: 260 }}
        >
          <MenuItem value="off">Off</MenuItem>
          <MenuItem value="built">Built images only</MenuItem>
          <MenuItem value="all">All images</MenuItem>
        </TextField>
        {existingKeys.length > 0 ? (
          <Box sx={{ display: "flex", gap: 0.75, flexWrap: "wrap" }}>
            {existingKeys.map((k) => (
              <Chip
                key={k.keyId}
                size="small"
                variant="outlined"
                label={`${k.keyId} (${k.algorithm})`}
              />
            ))}
          </Box>
        ) : null}
        {canManage ? (
          <TextField
            size="small"
            multiline
            minRows={2}
            label="Add public signing key (PEM, optional)"
            placeholder="-----BEGIN PUBLIC KEY-----"
            value={newKeyPem}
            onChange={(e) => setNewKeyPem(e.target.value)}
            disabled={pending}
            inputProps={{
              "data-testid": "verified-images-pem",
              style: { fontFamily: MONO_FONT },
            }}
          />
        ) : null}
        <Box>
          <Button
            size="small"
            variant="contained"
            disabled={!canManage || pending}
            onClick={handleSaveVerified}
            data-testid="verified-images-save"
          >
            Save signature policy
          </Button>
        </Box>

        <Box
          sx={{
            pt: 1.5,
            borderTop: "1px solid",
            borderColor: "divider",
            display: "flex",
            flexDirection: "column",
            gap: 1,
          }}
        >
          <Typography typography="s2" fontWeight={600}>
            Vulnerability gate policy
          </Typography>
          <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap" }}>
            <TextField
              select
              size="small"
              label="Gate mode"
              value={vulnMode}
              onChange={(e) => setVulnMode(e.target.value)}
              disabled={!canManage || pending}
              inputProps={{ "data-testid": "vuln-mode-select" }}
            >
              <MenuItem value="off">Off</MenuItem>
              <MenuItem value="warn">Warn</MenuItem>
              <MenuItem value="block">Block deploy</MenuItem>
            </TextField>
            <TextField
              select
              size="small"
              label="Packages checked"
              value={coverage}
              onChange={(e) => setCoverage(e.target.value)}
              disabled={!canManage || pending}
              inputProps={{ "data-testid": "vuln-coverage-select" }}
              sx={{ minWidth: 200 }}
            >
              <MenuItem value={ALL_PACKAGES}>npm and system packages</MenuItem>
              <MenuItem value="npm">npm packages only</MenuItem>
            </TextField>
            <TextField
              select
              size="small"
              label="Minimum severity"
              value={minSeverity}
              onChange={(e) => setMinSeverity(e.target.value)}
              disabled={!canManage || pending}
              inputProps={{ "data-testid": "vuln-severity-select" }}
            >
              <MenuItem value="CRITICAL">Critical</MenuItem>
              <MenuItem value="HIGH">High</MenuItem>
              <MenuItem value="MODERATE">Moderate</MenuItem>
              <MenuItem value="LOW">Low</MenuItem>
            </TextField>
            <TextField
              select
              size="small"
              label="Unknown severity"
              value={unknownSeverity}
              onChange={(e) => setUnknownSeverity(e.target.value)}
              disabled={!canManage || pending}
            >
              <MenuItem value="block">Block</MenuItem>
              <MenuItem value="warn">Warn</MenuItem>
              <MenuItem value="ignore">Ignore</MenuItem>
            </TextField>
            <TextField
              select
              size="small"
              label="Missing OS inventory"
              value={osNotCollected}
              onChange={(e) => setOsNotCollected(e.target.value)}
              disabled={!canManage || pending}
            >
              <MenuItem value="block">Block</MenuItem>
              <MenuItem value="allow">Allow</MenuItem>
            </TextField>
          </Box>
          <Box>
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled={!canManage || pending}
              onClick={handleSaveVulnPolicy}
              data-testid="vuln-policy-save"
            >
              Save vulnerability policy
            </Button>
          </Box>

          {waivers.length > 0 ? (
            <Box sx={{ display: "flex", flexDirection: "column", gap: 0.75, mt: 0.5 }}>
              {waivers.map((w) => (
                <Box
                  key={w.id}
                  sx={{
                    p: 1,
                    border: "1px solid",
                    borderColor: "divider",
                    borderRadius: 1,
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    gap: 1,
                  }}
                >
                  <Typography typography="s3" sx={{ fontFamily: MONO_FONT }}>
                    {w.advisory} · {w.package} (expires {w.expiresAt})
                  </Typography>
                  {canManage ? (
                    <DangerButton
                      title={`Remove the waiver for ${w.advisory} in ${w.package}?`}
                      description="The next deploy can be stopped by this advisory again."
                      disabled={pending}
                      onConfirm={() => handleDeleteWaiver(w.id)}
                      testId={`waiver-delete-${w.id}`}
                    >
                      Remove
                    </DangerButton>
                  ) : null}
                </Box>
              ))}
            </Box>
          ) : null}

          {canManage ? (
            <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap", alignItems: "center", mt: 0.5 }}>
              <TextField
                size="small"
                label="Advisory ID"
                placeholder="GHSA-xxxx-xxxx-xxxx"
                value={waiverAdvisory}
                onChange={(e) => setWaiverAdvisory(e.target.value)}
                disabled={pending}
                inputProps={{ "data-testid": "waiver-advisory-input" }}
              />
              <TextField
                size="small"
                label="Package"
                placeholder="lodash"
                value={waiverPkg}
                onChange={(e) => setWaiverPkg(e.target.value)}
                disabled={pending}
                inputProps={{ "data-testid": "waiver-package-input" }}
              />
              <TextField
                size="small"
                type="date"
                label="Expires"
                InputLabelProps={{ shrink: true }}
                value={waiverExpires}
                onChange={(e) => setWaiverExpires(e.target.value)}
                disabled={pending}
                inputProps={{ "data-testid": "waiver-expires-input" }}
              />
              <TextField
                size="small"
                label="Reason"
                value={waiverReason}
                onChange={(e) => setWaiverReason(e.target.value)}
                disabled={pending}
                inputProps={{ "data-testid": "waiver-reason-input" }}
              />
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                disabled={pending}
                onClick={handleAddWaiver}
                data-testid="waiver-add-btn"
              >
                Add waiver
              </Button>
            </Box>
          ) : null}
        </Box>
      </Box>
      <FeedbackBanners error={error} notice={notice} testIdPrefix="supply-chain" />
    </SettingsCard>
  );
}

VerifiedImagesAndVulnCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onUpdated: PropTypes.func,
};

function DeploymentAlertsCard({ deployment, canManage }) {
  const api = useDeploymentsApi();
  // Undefined while they are being read; null when they could not be read.
  const [alerts, setAlerts] = useState(undefined);
  const [targets, setTargets] = useState(undefined);
  const [unavailable, setUnavailable] = useState(false);
  const [alertKind, setAlertKind] = useState("metric");
  const [metric, setMetric] = useState("error_rate");
  const [threshold, setThreshold] = useState("0.05");
  const [windowMinutes, setWindowMinutes] = useState("5");
  const [minCalls, setMinCalls] = useState("20");
  const [selectedEvent, setSelectedEvent] = useState("deploy_failed");
  const [targetId, setTargetId] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const [makeAlert, noteAlerts] = useMake(
    deployment.id,
    "alert",
    "Failed to create alert rule.",
  );

  /** Gives the rules, or null when they could not be read. */
  const load = async () => {
    if (typeof api?.listAlerts !== "function") return null;
    const loadTargets = async () => {
      if (typeof api.listAlertNotificationTargets !== "function") return;
      const listed = await api
        .listAlertNotificationTargets(deployment.id)
        .catch(() => null);
      if (!Array.isArray(listed)) {
        // What was read before stays, and with it the choice made from it.
        setTargets((before) => before ?? null);
        return;
      }
      setTargets(listed);
      // The server refuses a target that is gone, and nobody could see it here.
      setTargetId((chosen) =>
        listed.some((row) => row.id === chosen) ? chosen : "",
      );
    };
    const loadAlerts = async () => {
      try {
        const listed = await api.listAlerts(deployment.id);
        const rows = Array.isArray(listed) ? listed : [];
        setAlerts(rows);
        noteAlerts(rows);
        setUnavailable(false);
        return rows;
      } catch (err) {
        // What was read once is there: a later reading that fails takes nothing away.
        if (!alerts && isFeatureUnavailable(err)) setUnavailable(true);
        else setError(errorText(err, "Failed to load deployment alerts."));
        setAlerts((before) => before ?? null);
        return null;
      }
    };
    const [rows] = await Promise.all([loadAlerts(), loadTargets()]);
    return rows;
  };

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [api, deployment.id]);

  const handleCreate = async () => {
    if (typeof api?.createAlert !== "function") return;
    let payload;
    if (alertKind === "event") {
      payload = {
        kind: "event",
        events: [selectedEvent],
        ...(targetId ? { notificationSubscriptionId: targetId } : {}),
      };
    } else {
      const thr = Number(threshold);
      const win = Number(windowMinutes);
      const calls = Number(minCalls);
      if (!Number.isFinite(thr) || thr <= 0) {
        setNotice("");
        setError("Alert threshold must be a positive number.");
        return;
      }
      payload = {
        metric,
        threshold: thr,
        windowMinutes: win,
        minCalls: Number.isSafeInteger(calls) && calls >= 1 ? calls : 20,
        ...(targetId ? { notificationSubscriptionId: targetId } : {}),
      };
    }
    setPending(true);
    setError("");
    setNotice("");
    const { answer, error: failed } = await makeAlert({
      input: payload,
      send: (asked, idempotencyKey) =>
        api.createAlert(deployment.id, asked, { idempotencyKey }),
      rows: alerts,
      read: load,
      like: isAlertLike(payload),
    });
    if (failed) {
      setError(failed);
    } else {
      setError("");
      setNotice("Deployment alert rule created.");
      if (answer) await load();
    }
    setPending(false);
  };

  const handleDelete = async (ruleId) => {
    if (typeof api?.deleteAlert !== "function") return;
    setPending(true);
    setError("");
    setNotice("");
    try {
      await api.deleteAlert(deployment.id, ruleId);
      setNotice("Alert rule removed.");
      await load();
    } catch (err) {
      setError(errorText(err, "Failed to remove alert rule."));
    } finally {
      setPending(false);
    }
  };

  return (
    <SettingsCard
      title="Deployment alerts"
      description="Alert on error rates, p95 latency, replica restarts, resource pressure, or deployment lifecycle events."
      testId="settings-alerts"
    >
      {unavailable ? (
        <Typography typography="s2" color="text.secondary">
          Deployment alerts are not enabled on this server.
        </Typography>
      ) : (
        <>
          {alerts === undefined ? (
            <Typography typography="s2" color="text.secondary">
              Loading alert rules…
            </Typography>
          ) : null}
          {alerts?.length === 0 ? (
            <Typography typography="s2" color="text.secondary">
              No alert rules configured.
            </Typography>
          ) : null}
          {alerts?.length > 0 ? (
            <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
              {alerts.map((rule) => (
                <Box
                  key={rule.id}
                  data-testid={`alert-row-${rule.id}`}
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
                  <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }}>
                    <Typography typography="s2" fontWeight={600}>
                      {alertName(rule)}
                    </Typography>
                    <Typography typography="s2" color="text.secondary">
                      {toldBy(rule, targets)}
                    </Typography>
                    {rule.state ? (
                      <Chip
                        size="small"
                        variant="outlined"
                        color={rule.state === "firing" ? "error" : "default"}
                        label={rule.state}
                      />
                    ) : null}
                  </Box>
                  {canManage ? (
                    <DangerButton
                      title="Delete this alert?"
                      description={
                        rule.notificationSubscriptionId
                          ? `${alertName(rule)}. This alert tells nobody any more when it happens.`
                          : `${alertName(rule)}. This alert sends no message. After this the page does not show it any more.`
                      }
                      disabled={pending}
                      onConfirm={() => handleDelete(rule.id)}
                      testId={`alert-delete-${rule.id}`}
                    >
                      Delete
                    </DangerButton>
                  ) : null}
                </Box>
              ))}
            </Box>
          ) : null}

          {canManage ? (
            <Box
              sx={{
                pt: 1.5,
                borderTop: "1px solid",
                borderColor: "divider",
                display: "flex",
                gap: 1,
                flexWrap: "wrap",
                alignItems: "center",
              }}
            >
              <TextField
                select
                size="small"
                label="Rule type"
                value={alertKind}
                onChange={(e) => setAlertKind(e.target.value)}
                disabled={pending}
                inputProps={{ "data-testid": "alert-kind-select" }}
              >
                <MenuItem value="metric">Metric threshold</MenuItem>
                <MenuItem value="event">Lifecycle event</MenuItem>
              </TextField>

              {alertKind === "metric" ? (
                <>
                  <TextField
                    select
                    size="small"
                    label="Metric"
                    value={metric}
                    onChange={(e) => setMetric(e.target.value)}
                    disabled={pending}
                    inputProps={{ "data-testid": "alert-metric-select" }}
                  >
                    {ALERT_METRICS.map((m) => (
                      <MenuItem key={m} value={m}>
                        {m}
                      </MenuItem>
                    ))}
                  </TextField>
                  <TextField
                    size="small"
                    type="number"
                    label="Threshold"
                    value={threshold}
                    onChange={(e) => setThreshold(e.target.value)}
                    disabled={pending}
                    inputProps={{ step: "any", "data-testid": "alert-threshold-input" }}
                    sx={{ width: 120 }}
                  />
                  <TextField
                    select
                    size="small"
                    label="Window"
                    value={windowMinutes}
                    onChange={(e) => setWindowMinutes(e.target.value)}
                    disabled={pending}
                    inputProps={{ "data-testid": "alert-window-select" }}
                  >
                    {ALERT_WINDOWS.map((w) => (
                      <MenuItem key={w} value={String(w)}>
                        {w} min
                      </MenuItem>
                    ))}
                  </TextField>
                  <TextField
                    size="small"
                    type="number"
                    label="Min calls"
                    value={minCalls}
                    onChange={(e) => setMinCalls(e.target.value)}
                    disabled={pending}
                    inputProps={{ min: 1, max: 100000 }}
                    sx={{ width: 110 }}
                  />
                </>
              ) : (
                <TextField
                  select
                  size="small"
                  label="Event"
                  value={selectedEvent}
                  onChange={(e) => setSelectedEvent(e.target.value)}
                  disabled={pending}
                  inputProps={{ "data-testid": "alert-event-select" }}
                >
                  {ALERT_EVENT_KINDS.map((ev) => (
                    <MenuItem key={ev} value={ev}>
                      {ev}
                    </MenuItem>
                  ))}
                </TextField>
              )}

              {targets?.length > 0 ? (
                <TextField
                  select
                  size="small"
                  label="Notification target"
                  value={targetId}
                  onChange={(e) => setTargetId(e.target.value)}
                  disabled={pending}
                  sx={{ minWidth: 170 }}
                  InputLabelProps={{ shrink: true }}
                  SelectProps={{ displayEmpty: true }}
                >
                  <MenuItem value="">{noMessage(alertKind)}</MenuItem>
                  {targets.map((t) => (
                    <MenuItem key={t.id} value={t.id}>
                      {t.name} ({t.channel})
                    </MenuItem>
                  ))}
                </TextField>
              ) : null}

              <Button
                size="small"
                variant="contained"
                disabled={pending}
                onClick={handleCreate}
                data-testid="alert-create-btn"
              >
                {pending ? "Adding…" : "Add alert"}
              </Button>
              {noTargetWords(targets, alertKind) ? (
                <Typography
                  typography="s2"
                  color="text.secondary"
                  sx={{ flexBasis: "100%" }}
                  data-testid="alert-no-target"
                >
                  {noTargetWords(targets, alertKind)}
                </Typography>
              ) : null}
            </Box>
          ) : null}
        </>
      )}
      <FeedbackBanners error={error} notice={notice} testIdPrefix="alerts" />
    </SettingsCard>
  );
}

DeploymentAlertsCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
};

export default function HealthAlertsSettingsSection({
  deployment,
  canManage,
  onUpdated,
}) {
  return (
    <Box
      data-testid="settings-section-health"
      sx={{ display: "flex", flexDirection: "column", gap: 2 }}
    >
      {!canManage ? (
        <RoleReadOnlyNotice verb="change health checks, rollback, verification, or alerts" />
      ) : null}
      <HealthCheckCard
        deployment={deployment}
        canManage={canManage}
        onUpdated={onUpdated}
      />
      <AutoRollbackCard
        deployment={deployment}
        canManage={canManage}
        onUpdated={onUpdated}
      />
      <VerifiedImagesAndVulnCard
        deployment={deployment}
        canManage={canManage}
        onUpdated={onUpdated}
      />
      <DeploymentAlertsCard deployment={deployment} canManage={canManage} />
    </Box>
  );
}

HealthAlertsSettingsSection.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onUpdated: PropTypes.func,
};
