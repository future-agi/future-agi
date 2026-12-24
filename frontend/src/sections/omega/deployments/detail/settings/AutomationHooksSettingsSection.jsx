import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Checkbox from "@mui/material/Checkbox";
import Chip from "@mui/material/Chip";
import FormControlLabel from "@mui/material/FormControlLabel";
import MenuItem from "@mui/material/MenuItem";
import Switch from "@mui/material/Switch";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import { useDeploymentsApi } from "../../api/DeploymentsApiContext";
import { NOTIFICATION_EVENTS } from "../../api/deploymentSettingsApi";
import { newIdempotencyKey } from "../../api/idempotency";
import { isBusy, liveRevisionOf } from "../../lib/format";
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

/** What a row is called, there and in the question before it goes. */
const cronName = (job) => `${job.schedule} · ${job.method} ${job.path}`;
const NOTIFICATION_KINDS = [
  {
    kind: "webhook",
    label: "Webhook subscription",
    word: "Webhook",
    none: "There is no webhook subscription that is active and has a signing secret.",
  },
  {
    kind: "slack",
    label: "Slack channel",
    word: "Slack",
    none: "Slack lists no channel for this workspace. It has to be connected first.",
  },
  {
    kind: "email",
    label: "Member email",
    word: "Email",
    none: "The server knows no email address of a member.",
  },
];
/** The server takes no more members than this in one rule. */
const MAX_MEMBERS = 10;

const EVENT_WORDS = {
  rolled_back: "rolled back",
  rollback_failed: "rollback failed",
  "model_spend.threshold": "model spend at its limit",
  base_updated: "newer base image",
};
const eventWords = (event) => EVENT_WORDS[event] ?? event;

/** What a rule can go to, per kind. `null`: not known, so it has to be typed. */
function notificationChoices(targetKinds, subscriptions) {
  const listed = (kind, key) =>
    (Array.isArray(targetKinds) ? targetKinds : []).find(
      (target) => target?.kind === kind,
    )?.[key] ?? [];
  return {
    webhook:
      subscriptions?.map(({ id, name, channel }) => ({
        id,
        label: channel && channel !== name ? `${name} (${channel})` : name,
      })) ?? null,
    slack: listed("slack", "channels").map(({ id, name }) => ({
      id,
      label: `#${name}`,
    })),
    email: listed("email", "recipients")
      // A placeholder of the server: no mail reaches an address like that.
      .filter(({ email }) => !/\.invalid$/i.test(email ?? ""))
      .map(({ accountId, email }) => ({ id: accountId, label: email })),
  };
}

/** Where it goes and for what: two rules can be for the same events. */
function notificationName(rule, choices) {
  const { kind, word } =
    NOTIFICATION_KINDS.find((row) => row.kind === rule.kind) ??
    NOTIFICATION_KINDS[0];
  const ids = {
    webhook: [rule.notificationSubscriptionId],
    slack: [rule.slackChannelId],
    email: rule.memberAccountIds ?? [],
  }[kind];
  const where = ids
    .filter(Boolean)
    .map((id) => choices[kind]?.find((row) => row.id === id)?.label ?? id);
  const to = kind === "email" && where.length > 0 ? "to" : "";
  const events = (rule.events || []).map(eventWords);
  return `${[word, to, where.join(", ")].filter(Boolean).join(" ")}: ${events.join(", ")}`;
}

function CronJobsCard({ deployment, canManage }) {
  const api = useDeploymentsApi();
  const [jobs, setJobs] = useState([]);
  const [runsByJob, setRunsByJob] = useState({});
  const [unavailable, setUnavailable] = useState(false);
  const [schedule, setSchedule] = useState("*/15 * * * *");
  const [method, setMethod] = useState("POST");
  const [path, setPath] = useState("/cron/tick");
  const [timeoutMs, setTimeoutMs] = useState("30000");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const load = async () => {
    if (typeof api?.listCronJobs !== "function") return;
    try {
      const rows = await api.listCronJobs(deployment.id);
      setJobs(Array.isArray(rows) ? rows : []);
      setUnavailable(false);
    } catch (err) {
      if (isFeatureUnavailable(err)) setUnavailable(true);
      else setError(errorText(err, "Failed to load cron jobs."));
    }
  };

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [api, deployment.id]);

  const handleCreate = async () => {
    if (typeof api?.createCronJob !== "function") return;
    const ms = Number(timeoutMs);
    if (!schedule.trim() || !path.trim().startsWith("/")) {
      setError("Enter a 5-field cron schedule and a relative path starting with /.");
      return;
    }
    if (!Number.isSafeInteger(ms) || ms < 1000 || ms > 300_000) {
      setError("Cron timeout must be between 1,000 and 300,000 ms.");
      return;
    }
    setPending(true);
    setError("");
    setNotice("");
    try {
      await api.createCronJob(
        deployment.id,
        {
          schedule: schedule.trim(),
          method,
          path: path.trim(),
          timeoutMs: ms,
          enabled: true,
        },
        { idempotencyKey: newIdempotencyKey("cron") },
      );
      setNotice("Cron job created.");
      await load();
    } catch (err) {
      setError(errorText(err, "Failed to create cron job."));
    } finally {
      setPending(false);
    }
  };

  const handleToggle = async (job) => {
    if (typeof api?.updateCronJob !== "function") return;
    setPending(true);
    setError("");
    setNotice("");
    try {
      await api.updateCronJob(deployment.id, job.id, { enabled: !job.enabled });
      setNotice(job.enabled ? "Cron job paused." : "Cron job enabled.");
      await load();
    } catch (err) {
      setError(errorText(err, "Failed to update cron job."));
    } finally {
      setPending(false);
    }
  };

  const handleRunNow = async (jobId) => {
    if (typeof api?.runCronJob !== "function") return;
    setPending(true);
    setError("");
    setNotice("");
    try {
      await api.runCronJob(deployment.id, jobId);
      setNotice("Manual cron run queued.");
    } catch (err) {
      setError(errorText(err, "Failed to trigger cron job."));
    } finally {
      setPending(false);
    }
  };

  const handleShowRuns = async (jobId) => {
    if (typeof api?.listCronRuns !== "function") return;
    try {
      const runs = await api.listCronRuns(deployment.id, jobId);
      setRunsByJob((prev) => ({ ...prev, [jobId]: Array.isArray(runs) ? runs : [] }));
    } catch (err) {
      setError(errorText(err, "Failed to load cron run history."));
    }
  };

  const handleDelete = async (jobId) => {
    if (typeof api?.deleteCronJob !== "function") return;
    setPending(true);
    setError("");
    setNotice("");
    try {
      await api.deleteCronJob(deployment.id, jobId);
      setNotice("Cron job deleted.");
      await load();
    } catch (err) {
      setError(errorText(err, "Failed to delete cron job."));
    } finally {
      setPending(false);
    }
  };

  return (
    <SettingsCard
      title="Cron jobs"
      description="Schedule up to 10 recurring HTTP requests against paths on this deployment."
      testId="settings-cron-jobs"
    >
      {unavailable ? (
        <Typography typography="s2" color="text.secondary">
          Cron jobs are not enabled on this server.
        </Typography>
      ) : (
        <>
          {jobs.length === 0 ? (
            <Typography typography="s2" color="text.secondary">
              No scheduled cron jobs configured.
            </Typography>
          ) : (
            <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
              {jobs.map((job) => (
                <Box
                  key={job.id}
                  data-testid={`cron-row-${job.id}`}
                  sx={{
                    p: 1.25,
                    border: "1px solid",
                    borderColor: "divider",
                    borderRadius: 1,
                    display: "flex",
                    flexDirection: "column",
                    gap: 1,
                  }}
                >
                  <Box
                    sx={{
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "space-between",
                      gap: 1.5,
                      flexWrap: "wrap",
                    }}
                  >
                    <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }}>
                      <Typography typography="s2" sx={{ fontFamily: MONO_FONT, fontWeight: 600 }}>
                        {cronName(job)}
                      </Typography>
                      <Chip
                        size="small"
                        variant="outlined"
                        color={job.enabled ? "success" : "default"}
                        label={job.enabled ? "Enabled" : "Paused"}
                      />
                      {job.lastStatus ? (
                        <Chip
                          size="small"
                          variant="outlined"
                          label={`Last: ${job.lastStatus}`}
                        />
                      ) : null}
                    </Box>
                    <Box sx={{ display: "flex", gap: 1, alignItems: "center", flexWrap: "wrap" }}>
                      <Button
                        size="small"
                        variant="outlined"
                        color="inherit"
                        onClick={() => handleShowRuns(job.id)}
                        data-testid={`cron-runs-btn-${job.id}`}
                      >
                        History
                      </Button>
                      {canManage ? (
                        <>
                          <Switch
                            size="small"
                            checked={Boolean(job.enabled)}
                            disabled={pending}
                            onChange={() => handleToggle(job)}
                            inputProps={{ "data-testid": `cron-toggle-${job.id}` }}
                          />
                          <Button
                            size="small"
                            variant="outlined"
                            color="primary"
                            disabled={pending}
                            onClick={() => handleRunNow(job.id)}
                            data-testid={`cron-run-now-${job.id}`}
                          >
                            Run now
                          </Button>
                          <DangerButton
                            title="Delete this cron job?"
                            description={`${cronName(job)} runs no more, and the list of its past runs is deleted with it.`}
                            disabled={pending}
                            onConfirm={() => handleDelete(job.id)}
                            testId={`cron-delete-${job.id}`}
                          >
                            Delete
                          </DangerButton>
                        </>
                      ) : null}
                    </Box>
                  </Box>
                  {Array.isArray(runsByJob[job.id]) ? (
                    <Box sx={{ pl: 1, borderLeft: "2px solid", borderColor: "divider" }}>
                      {runsByJob[job.id].length === 0 ? (
                        <Typography typography="s3" color="text.secondary">
                          No runs recorded yet.
                        </Typography>
                      ) : (
                        runsByJob[job.id].slice(0, 5).map((r) => (
                          <Typography
                            key={r.id}
                            typography="s3"
                            color="text.secondary"
                            sx={{ fontFamily: MONO_FONT }}
                          >
                            {r.startedAt} · {r.trigger} · {r.status}
                            {r.httpStatus ? ` (HTTP ${r.httpStatus})` : ""} · {r.durationMs}ms
                          </Typography>
                        ))
                      )}
                    </Box>
                  ) : null}
                </Box>
              ))}
            </Box>
          )}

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
                size="small"
                label="Cron schedule (UTC)"
                value={schedule}
                onChange={(e) => setSchedule(e.target.value)}
                disabled={pending}
                inputProps={{
                  "data-testid": "cron-schedule-input",
                  style: { fontFamily: MONO_FONT },
                }}
              />
              <TextField
                select
                size="small"
                label="Method"
                value={method}
                onChange={(e) => setMethod(e.target.value)}
                disabled={pending}
                inputProps={{ "data-testid": "cron-method-select" }}
              >
                <MenuItem value="GET">GET</MenuItem>
                <MenuItem value="POST">POST</MenuItem>
              </TextField>
              <TextField
                size="small"
                label="Path"
                value={path}
                onChange={(e) => setPath(e.target.value)}
                disabled={pending}
                inputProps={{
                  "data-testid": "cron-path-input",
                  style: { fontFamily: MONO_FONT },
                }}
              />
              <TextField
                size="small"
                type="number"
                label="Timeout (ms)"
                value={timeoutMs}
                onChange={(e) => setTimeoutMs(e.target.value)}
                disabled={pending}
                inputProps={{ min: 1000, max: 300000 }}
                sx={{ width: 130 }}
              />
              <Button
                size="small"
                variant="contained"
                disabled={pending}
                onClick={handleCreate}
                data-testid="cron-create-btn"
              >
                {pending ? "Adding…" : "Add cron job"}
              </Button>
            </Box>
          ) : null}
        </>
      )}
      <FeedbackBanners error={error} notice={notice} testIdPrefix="cron-jobs" />
    </SettingsCard>
  );
}

CronJobsCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
};

function DeployHooksCard({ deployment, canManage }) {
  const api = useDeploymentsApi();
  const [hooks, setHooks] = useState([]);
  const [unavailable, setUnavailable] = useState(false);
  const [name, setName] = useState("");
  const [createdHook, setCreatedHook] = useState(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const load = async () => {
    if (typeof api?.listDeployHooks !== "function") return;
    try {
      const rows = await api.listDeployHooks(deployment.id);
      setHooks(Array.isArray(rows) ? rows : []);
      setUnavailable(false);
    } catch (err) {
      if (isFeatureUnavailable(err)) setUnavailable(true);
      else setError(errorText(err, "Failed to load deploy hooks."));
    }
  };

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [api, deployment.id]);

  const handleCreate = async () => {
    if (typeof api?.createDeployHook !== "function") return;
    if (!name.trim()) {
      setError("Enter a name for the deploy hook.");
      return;
    }
    setPending(true);
    setError("");
    setNotice("");
    setCreatedHook(null);
    try {
      const res = await api.createDeployHook(deployment.id, { name: name.trim() });
      setName("");
      setCreatedHook(res);
      setNotice("Deploy hook created. Copy its URL and token now; the token is shown once.");
      await load();
    } catch (err) {
      setError(errorText(err, "Failed to create deploy hook."));
    } finally {
      setPending(false);
    }
  };

  const handleRotate = async (hookId) => {
    if (typeof api?.rotateDeployHook !== "function") return;
    setPending(true);
    setError("");
    setNotice("");
    setCreatedHook(null);
    try {
      const res = await api.rotateDeployHook(deployment.id, hookId);
      setCreatedHook(res);
      setNotice("Deploy hook token rotated.");
      await load();
    } catch (err) {
      setError(errorText(err, "Failed to rotate deploy hook."));
    } finally {
      setPending(false);
    }
  };

  const handleRevoke = async (hookId) => {
    if (typeof api?.revokeDeployHook !== "function") return;
    setPending(true);
    setError("");
    setNotice("");
    try {
      await api.revokeDeployHook(deployment.id, hookId);
      setNotice("Deploy hook revoked.");
      await load();
    } catch (err) {
      setError(errorText(err, "Failed to revoke deploy hook."));
    } finally {
      setPending(false);
    }
  };

  return (
    <SettingsCard
      title="Deploy hooks"
      description="Inbound webhook URLs that trigger a fresh redeploy when called with their bearer token."
      testId="settings-deploy-hooks"
    >
      {createdHook?.url ? (
        <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
          <CopyableValue
            label={`Trigger URL for ${createdHook.name}`}
            value={createdHook.url}
            testId="deploy-hook-url-reveal"
            secret
          />
          {createdHook.token ? (
            <CopyableValue
              label="Bearer token (shown once)"
              value={createdHook.token}
              testId="deploy-hook-token-reveal"
              secret
            />
          ) : null}
        </Box>
      ) : null}
      {unavailable ? (
        <Typography typography="s2" color="text.secondary">
          Deploy hooks are not enabled for this workspace.
        </Typography>
      ) : (
        <>
          {hooks.length === 0 ? (
            <Typography typography="s2" color="text.secondary">
              No deploy hooks created yet.
            </Typography>
          ) : (
            <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
              {hooks.map((h) => (
                <Box
                  key={h.id}
                  data-testid={`deploy-hook-row-${h.id}`}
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
                    <Typography typography="s2" fontWeight={600}>
                      {h.name}
                    </Typography>
                    <Typography typography="s3" color="text.secondary">
                      {h.lastTriggeredAt
                        ? `Last triggered ${h.lastTriggeredAt}`
                        : "Never triggered"}
                    </Typography>
                  </Box>
                  {canManage ? (
                    <Box sx={{ display: "flex", gap: 1 }}>
                      <DangerButton
                        title={`Make a new token for the deploy hook ${h.name}?`}
                        description="The current token stops at once. Whatever calls the hook with it can start no deploy until you give it the new one. The address stays the same."
                        color="inherit"
                        disabled={pending}
                        onConfirm={() => handleRotate(h.id)}
                        testId={`deploy-hook-rotate-${h.id}`}
                      >
                        Rotate
                      </DangerButton>
                      <DangerButton
                        title={`Revoke the deploy hook ${h.name}?`}
                        description="Whatever calls its address can no longer start a deploy. A new hook gets another address and token."
                        disabled={pending}
                        onConfirm={() => handleRevoke(h.id)}
                        testId={`deploy-hook-revoke-${h.id}`}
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
                label="Hook name"
                placeholder="ci-release"
                value={name}
                onChange={(e) => setName(e.target.value)}
                disabled={pending}
                inputProps={{ maxLength: 64, "data-testid": "deploy-hook-name-input" }}
              />
              <Button
                size="small"
                variant="contained"
                disabled={pending}
                onClick={handleCreate}
                data-testid="deploy-hook-create-btn"
              >
                {pending ? "Creating…" : "Create deploy hook"}
              </Button>
            </Box>
          ) : null}
        </>
      )}
      <FeedbackBanners error={error} notice={notice} testIdPrefix="deploy-hooks" />
    </SettingsCard>
  );
}

DeployHooksCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
};

function RunWebhooksAndNoticesCard({ deployment, canManage, onUpdated }) {
  const api = useDeploymentsApi();
  const live = liveRevisionOf(deployment);
  const existingHooks = deployment.runWebhooks || live?.runWebhooks || {};
  const [originsText, setOriginsText] = useState(
    Array.isArray(existingHooks.origins) ? existingHooks.origins.join("\n") : "",
  );
  const [secretRef, setSecretRef] = useState(existingHooks.secretRef ?? "");
  const [notices, setNotices] = useState([]);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    const cur = deployment.runWebhooks || live?.runWebhooks || {};
    setOriginsText(Array.isArray(cur.origins) ? cur.origins.join("\n") : "");
    setSecretRef(cur.secretRef ?? "");
  }, [deployment.id, deployment.runWebhooks, live?.revision, live?.runWebhooks]);

  useEffect(() => {
    let cancelled = false;
    if (typeof api?.listRunNotices !== "function") return undefined;
    api
      .listRunNotices(deployment.id)
      .then((res) => {
        if (!cancelled && Array.isArray(res?.notices)) setNotices(res.notices);
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [api, deployment.id]);

  const secretOptions = Array.isArray(live?.secretRefs)
    ? live.secretRefs
    : Array.isArray(deployment.secretRefs)
      ? deployment.secretRefs
      : [];

  const handleSave = async () => {
    if (!live || typeof api?.updateRevisionEnv !== "function") return;
    const origins = originsText
      .split(/\r?\n/u)
      .map((s) => s.trim())
      .filter(Boolean);
    if (origins.length > 0 && !secretRef.trim()) {
      setError("Choose a signing secret reference when configuring run webhook origins.");
      return;
    }
    setSaving(true);
    setError("");
    setNotice("");
    try {
      const updated = await api.updateRevisionEnv(
        deployment.id,
        live.revision,
        {
          expectedRevision: live.revision,
          runWebhooks: {
            origins,
            secretRef: origins.length > 0 ? secretRef.trim() : null,
          },
        },
        { idempotencyKey: newIdempotencyKey("run-webhooks") },
      );
      setNotice(
        origins.length > 0
          ? "Run webhook origins saved; a new revision is deploying."
          : "Run webhooks removed; a new revision is deploying.",
      );
      onUpdated?.(updated);
    } catch (err) {
      setError(errorText(err, "Failed to update run webhooks."));
    } finally {
      setSaving(false);
    }
  };

  return (
    <SettingsCard
      title="Run webhooks & run notices"
      description="Allow runs to post signed callbacks to trusted HTTPS origins and inspect recent run notice deliveries."
      testId="settings-run-webhooks"
    >
      <TextField
        size="small"
        multiline
        minRows={2}
        label="Allowed callback HTTPS origins (one per line)"
        placeholder="https://hooks.example.com"
        value={originsText}
        onChange={(e) => setOriginsText(e.target.value)}
        disabled={!canManage || !live || saving}
        inputProps={{
          "data-testid": "run-webhooks-origins-input",
          style: { fontFamily: MONO_FONT },
        }}
      />
      <TextField
        size="small"
        label="Signing secret reference name"
        placeholder={secretOptions[0] || "WEBHOOK_SIGNING_SECRET"}
        value={secretRef}
        onChange={(e) => setSecretRef(e.target.value)}
        disabled={!canManage || !live || saving}
        inputProps={{ "data-testid": "run-webhooks-secret-input" }}
      />
      <Box>
        <Button
          size="small"
          variant="contained"
          disabled={!canManage || !live || saving || isBusy(deployment.status)}
          onClick={handleSave}
          data-testid="run-webhooks-save"
        >
          {saving ? "Saving…" : "Save run webhooks"}
        </Button>
      </Box>
      {notices.length > 0 ? (
        <Box sx={{ pt: 1, borderTop: "1px solid", borderColor: "divider" }}>
          <Typography typography="s3" fontWeight={600} sx={{ mb: 0.5 }}>
            Recent run notices
          </Typography>
          {notices.slice(0, 5).map((n, idx) => (
            <Typography
              key={`${n.at}-${idx}`}
              typography="s3"
              color="text.secondary"
              sx={{ fontFamily: MONO_FONT }}
            >
              {n.at} · {n.event || "notice"} · {n.outcome} (HTTP {n.status})
            </Typography>
          ))}
        </Box>
      ) : null}
      <FeedbackBanners error={error} notice={notice} testIdPrefix="run-webhooks" />
    </SettingsCard>
  );
}

RunWebhooksAndNoticesCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onUpdated: PropTypes.func,
};

/** Choose where a rule goes; only what cannot be listed has to be typed. */
function NotificationTarget({ kind, choices, ids, onChange, disabled }) {
  const { label, none } = NOTIFICATION_KINDS.find((row) => row.kind === kind);
  if (choices?.length === 0)
    return (
      <Typography
        typography="s2"
        color="text.secondary"
        sx={{ alignSelf: "center" }}
        data-testid="notification-no-target"
      >
        {none}
      </Typography>
    );
  const several = kind === "email";
  const full = several && ids.length >= MAX_MEMBERS;
  return (
    <TextField
      select={Boolean(choices)}
      size="small"
      label={
        several ? "Members" : choices ? label : "Webhook subscription ID"
      }
      value={several ? ids : ids[0] ?? ""}
      onChange={(e) => onChange([].concat(e.target.value))}
      disabled={disabled}
      helperText={full ? `Up to ${MAX_MEMBERS} members in one rule.` : undefined}
      sx={{ minWidth: 220, maxWidth: "100%" }}
      SelectProps={several ? { multiple: true } : undefined}
      inputProps={{ "data-testid": "notification-target-input" }}
    >
      {choices?.map((row) => (
        <MenuItem
          key={row.id}
          value={row.id}
          disabled={full && !ids.includes(row.id)}
        >
          {row.label}
        </MenuItem>
      ))}
    </TextField>
  );
}

NotificationTarget.propTypes = {
  kind: PropTypes.string.isRequired,
  choices: PropTypes.array,
  ids: PropTypes.array.isRequired,
  onChange: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
};

function DeploymentNotificationsCard({ deployment, canManage }) {
  const api = useDeploymentsApi();
  const [rules, setRules] = useState([]);
  const [targetKinds, setTargetKinds] = useState([]);
  const [subscriptions, setSubscriptions] = useState(null);
  const [loaded, setLoaded] = useState(false);
  const [unavailable, setUnavailable] = useState(false);
  const [chosenKind, setChosenKind] = useState(null);
  const [targetIds, setTargetIds] = useState([]);
  const [events, setEvents] = useState(["failed", "rolled_back"]);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const load = async () => {
    if (typeof api?.listNotifications !== "function") return;
    try {
      const [res, listed] = await Promise.all([
        api.listNotifications(deployment.id),
        // Without the list its ID can still be typed.
        typeof api.listAlertNotificationTargets === "function"
          ? api.listAlertNotificationTargets(deployment.id).catch(() => null)
          : null,
      ]);
      setSubscriptions(Array.isArray(listed) ? listed : null);
      setRules(Array.isArray(res?.rules) ? res.rules : []);
      setTargetKinds(res?.targetKinds || []);
      setUnavailable(false);
    } catch (err) {
      if (isFeatureUnavailable(err)) setUnavailable(true);
      else setError(errorText(err, "Failed to load notification rules."));
    } finally {
      setLoaded(true);
    }
  };

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [api, deployment.id]);

  const toggleEvent = (ev) => {
    setEvents((prev) =>
      prev.includes(ev) ? prev.filter((item) => item !== ev) : [...prev, ev],
    );
  };

  const choices = notificationChoices(targetKinds, subscriptions);
  const kind =
    chosenKind ??
    NOTIFICATION_KINDS.find((row) => choices[row.kind]?.length)?.kind ??
    "webhook";
  const canSend = (toKind) =>
    toKind === "webhook" ||
    (Array.isArray(targetKinds) &&
      targetKinds.some(
        (target) => target?.kind === toKind && target.state === "ready",
      ));

  const nobody = NOTIFICATION_KINDS.every(
    (row) => choices[row.kind]?.length === 0,
  );

  const handleCreate = async () => {
    if (typeof api?.createNotification !== "function") return;
    const ids = targetIds.map((id) => id.trim()).filter(Boolean);
    if (events.length === 0 || ids.length === 0) {
      setError("Choose where it goes and at least one event.");
      return;
    }
    let payload;
    if (kind === "slack") {
      payload = { kind: "slack", events, slackChannelId: ids[0] };
    } else if (kind === "email") {
      payload = { kind: "email", events, memberAccountIds: ids };
    } else {
      payload = { events, notificationSubscriptionId: ids[0] };
    }
    setPending(true);
    setError("");
    setNotice("");
    try {
      await api.createNotification(deployment.id, payload, {
        idempotencyKey: newIdempotencyKey("notify"),
      });
      setTargetIds([]);
      setNotice("Deployment notification rule added.");
      await load();
    } catch (err) {
      setError(errorText(err, "Failed to add notification rule."));
    } finally {
      setPending(false);
    }
  };

  const handleDelete = async (ruleId) => {
    if (typeof api?.deleteNotification !== "function") return;
    setPending(true);
    setError("");
    setNotice("");
    try {
      await api.deleteNotification(deployment.id, ruleId);
      setNotice("Notification rule removed.");
      await load();
    } catch (err) {
      setError(errorText(err, "Failed to remove notification rule."));
    } finally {
      setPending(false);
    }
  };

  return (
    <SettingsCard
      title="Deployment notifications"
      description="Notify Slack channels, team members, or webhook subscriptions when deployments succeed, fail, or roll back."
      testId="settings-notifications"
    >
      {unavailable ? (
        <Typography typography="s2" color="text.secondary">
          Deployment notifications are not enabled on this server.
        </Typography>
      ) : (
        <>
          {rules.length === 0 ? (
            <Typography typography="s2" color="text.secondary">
              No notification rules configured.
            </Typography>
          ) : (
            <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
              {rules.map((r) => (
                <Box
                  key={r.id}
                  data-testid={`notification-row-${r.id}`}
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
                  <Typography
                    typography="s2"
                    sx={{ minWidth: 0, overflowWrap: "anywhere" }}
                  >
                    {notificationName(r, choices)}
                  </Typography>
                  {canManage ? (
                    <DangerButton
                      title="Remove this notification?"
                      description={`${notificationName(r, choices)}. Nobody is told about these events through it any more.`}
                      disabled={pending}
                      onConfirm={() => handleDelete(r.id)}
                      testId={`notification-delete-${r.id}`}
                    >
                      Remove
                    </DangerButton>
                  ) : null}
                </Box>
              ))}
            </Box>
          )}
          {canManage && loaded && nobody ? (
            <Typography
              typography="s2"
              color="text.secondary"
              data-testid="notification-nobody"
            >
              Nobody can be told yet.{" "}
              {NOTIFICATION_KINDS.map(({ kind: to, word, none }) =>
                canSend(to) ? none : `${word} is not set up on this server.`,
              ).join(" ")}
            </Typography>
          ) : null}
          {canManage && loaded && !nobody ? (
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
              <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap" }}>
                <TextField
                  select
                  size="small"
                  label="Send to"
                  value={kind}
                  onChange={(e) => {
                    setChosenKind(e.target.value);
                    setTargetIds([]);
                  }}
                  disabled={pending}
                  sx={{ minWidth: 200 }}
                  inputProps={{ "data-testid": "notification-kind-select" }}
                >
                  {NOTIFICATION_KINDS.map((row) => (
                    <MenuItem
                      key={row.kind}
                      value={row.kind}
                      disabled={!canSend(row.kind)}
                    >
                      {canSend(row.kind)
                        ? row.label
                        : `${row.label} (not set up on this server)`}
                    </MenuItem>
                  ))}
                </TextField>
                <NotificationTarget
                  key={kind}
                  kind={kind}
                  choices={choices[kind]}
                  ids={targetIds}
                  onChange={setTargetIds}
                  disabled={pending}
                />
              </Box>
              <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap" }}>
                {NOTIFICATION_EVENTS.map((ev) => (
                  <FormControlLabel
                    key={ev}
                    control={
                      <Checkbox
                        size="small"
                        checked={events.includes(ev)}
                        onChange={() => toggleEvent(ev)}
                        disabled={pending}
                      />
                    }
                    label={eventWords(ev)}
                  />
                ))}
              </Box>
              <Box>
                <Button
                  size="small"
                  variant="contained"
                  disabled={pending || choices[kind]?.length === 0}
                  onClick={handleCreate}
                  data-testid="notification-create-btn"
                >
                  {pending ? "Saving…" : "Add notification rule"}
                </Button>
              </Box>
            </Box>
          ) : null}
        </>
      )}
      <FeedbackBanners error={error} notice={notice} testIdPrefix="notifications" />
    </SettingsCard>
  );
}

DeploymentNotificationsCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
};

export default function AutomationHooksSettingsSection({
  deployment,
  canManage,
  onUpdated,
}) {
  return (
    <Box
      data-testid="settings-section-automation"
      sx={{ display: "flex", flexDirection: "column", gap: 2 }}
    >
      {!canManage ? (
        <RoleReadOnlyNotice verb="change cron jobs, hooks, webhooks, or notifications" />
      ) : null}
      <CronJobsCard deployment={deployment} canManage={canManage} />
      <DeployHooksCard deployment={deployment} canManage={canManage} />
      <RunWebhooksAndNoticesCard
        deployment={deployment}
        canManage={canManage}
        onUpdated={onUpdated}
      />
      <DeploymentNotificationsCard
        deployment={deployment}
        canManage={canManage}
      />
    </Box>
  );
}

AutomationHooksSettingsSection.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onUpdated: PropTypes.func,
};
