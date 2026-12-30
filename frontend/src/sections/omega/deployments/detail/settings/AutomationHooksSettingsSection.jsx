import React, { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import Autocomplete from "@mui/material/Autocomplete";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Checkbox from "@mui/material/Checkbox";
import Chip from "@mui/material/Chip";
import FormControlLabel from "@mui/material/FormControlLabel";
import MenuItem from "@mui/material/MenuItem";
import Switch from "@mui/material/Switch";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { Link as RouterLink, useLocation } from "react-router-dom";

import { paths } from "src/routes/paths";

import { useDeploymentsApi } from "../../api/DeploymentsApiContext";
import { NOTIFICATION_EVENTS } from "../../api/deploymentSettingsApi";
import { isUncertain, newIdempotencyKey } from "../../api/idempotency";
import { canNameSecret, serverSays, takesSecret } from "../../lib/cronJobs";
import { absoluteTime, isBusy, liveRevisionOf } from "../../lib/format";
import {
  MAX_MEMBERS,
  NOTIFICATION_KINDS,
  canSlackCome,
  eventWords,
  isCutOff,
  isSlackMissing,
  kindState,
  notificationChoices,
  notificationName,
  nothingToChooseWords,
  whyNobodyIsTold,
  whyNothing,
  whyNotOffered,
} from "../../lib/notificationTargets";
import { isNotSent } from "../../lib/switchover";
import {
  CopyableValue,
  DangerButton,
  FeedbackBanners,
  MONO_FONT,
  RoleReadOnlyNotice,
  SettingsCard,
  errorText,
  hasFields,
  isFeatureUnavailable,
  sameSet,
} from "./SettingsPrimitives";
import CronSecretSelect from "./CronSecretSelect";
import { useMake } from "./useMake";

/** What a row is called, there and in the question before it goes. */
const cronName = (job) => `${job.schedule} · ${job.method} ${job.path}`;

/** When it runs next, in the reader's own time; "" where the server does not say. */
const nextRunWords = (job) => {
  if (!job.enabled || job.nextRunAt === undefined) return "";
  return job.nextRunAt === null
    ? "No next run"
    : `Next run: ${absoluteTime(job.nextRunAt)}`;
};

const RUN_WORDS = { cut_off: "cut off" };
/** One line of the history. A run that never called the agent took no time. */
const runWords = (run) =>
  [
    absoluteTime(run.startedAt) || run.startedAt,
    run.trigger,
    `${RUN_WORDS[run.status] || run.status}${run.httpStatus ? ` (HTTP ${run.httpStatus})` : ""}`,
    run.skippedCount > 1 &&
      `${run.skippedCount} times, last ${absoluteTime(run.lastSkippedAt)}`,
    Number.isFinite(run.durationMs) && `${run.durationMs} ms`,
  ]
    .filter(Boolean)
    .join(" · ");

/** How often the page looks for the end of a run that was started here. */
const LOOK_MS = 2_000;

/** In place of an empty list: what is known of it. */
const listWords = (rows, none) => {
  if (rows === undefined) return "Loading\u2026";
  return rows ? none : "";
};

function CronJobsCard({ deployment, canManage }) {
  const api = useDeploymentsApi();
  // Undefined while they are being read; null when they could not be read.
  const [jobs, setJobs] = useState(undefined);
  const [runsByJob, setRunsByJob] = useState({});
  const [unavailable, setUnavailable] = useState(false);
  const [schedule, setSchedule] = useState("*/15 * * * *");
  const [method, setMethod] = useState("POST");
  const [path, setPath] = useState("/cron/tick");
  const [timeoutMs, setTimeoutMs] = useState("30000");
  const [secret, setSecret] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const [makeJob, noteJobs] = useMake(
    deployment.id,
    "cron",
    "Failed to create cron job.",
  );

  /** Gives the jobs, or null when they could not be read. */
  const load = async () => {
    if (typeof api?.listCronJobs !== "function") return null;
    try {
      const listed = await api.listCronJobs(deployment.id);
      const rows = Array.isArray(listed) ? listed : [];
      setJobs(rows);
      noteJobs(rows);
      setUnavailable(false);
      return rows;
    } catch (err) {
      // What was read once is there: a later reading that fails takes nothing away.
      if (!jobs && isFeatureUnavailable(err)) setUnavailable(true);
      else setError(errorText(err, "Failed to load cron jobs."));
      setJobs((before) => before ?? null);
      return null;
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
    const input = {
      schedule: schedule.trim(),
      method,
      path: path.trim(),
      timeoutMs: ms,
      enabled: true,
      ...(secret && canNameSecret(deployment, jobs)
        ? { accessTokenSecret: secret }
        : {}),
    };
    const { answer, error: failed } = await makeJob({
      input,
      send: (asked, idempotencyKey) =>
        api.createCronJob(deployment.id, asked, { idempotencyKey }),
      rows: jobs,
      read: load,
      like: (row) => hasFields(row, input, Object.keys(input)),
    });
    if (failed) {
      setError(serverSays(failed) || failed);
    } else {
      setNotice("Cron job created.");
      if (answer) await load();
    }
    setPending(false);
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

  const handleSecret = async (job, name) => {
    if (typeof api?.updateCronJob !== "function") return;
    setPending(true);
    setError("");
    setNotice("");
    try {
      await api.updateCronJob(deployment.id, job.id, {
        accessTokenSecret: name || null,
      });
      setNotice(
        name
          ? `The cron job takes the access token from ${name}.`
          : "The cron job names no secret now.",
      );
      await load();
    } catch (err) {
      setError(serverSays(err?.message) || errorText(err, "Failed to update cron job."));
    } finally {
      setPending(false);
    }
  };

  // The next look for each job whose run was started here.
  const follow = useRef(new Map());
  useEffect(() => {
    const looks = follow.current;
    return () => looks.forEach((timer) => clearTimeout(timer));
  }, []);

  /** Shows the end of a run that was started here, once the server has it. */
  const followRun = (job, known) => {
    const looks = follow.current;
    clearTimeout(looks.get(job.id));
    const until = Date.now() + (job.timeoutMs || 30_000) + 5 * LOOK_MS;
    const look = async () => {
      const runs = await api
        .listCronRuns(deployment.id, job.id)
        .catch(() => null);
      const ended =
        Array.isArray(runs) && runs.some(({ id }) => !known.has(id));
      if (ended) {
        looks.delete(job.id);
        setRunsByJob((prev) => ({ ...prev, [job.id]: runs }));
        if (looks.size === 0) setNotice("");
        load();
      } else if (Date.now() < until)
        looks.set(job.id, setTimeout(look, LOOK_MS));
      else looks.delete(job.id);
    };
    looks.set(job.id, setTimeout(look, LOOK_MS / 4));
  };

  const handleRunNow = async (job) => {
    if (typeof api?.runCronJob !== "function") return;
    setPending(true);
    setError("");
    setNotice("");
    try {
      const before = await api.listCronRuns(deployment.id, job.id).catch(() => null);
      await api.runCronJob(deployment.id, job.id);
      setNotice("Manual cron run queued.");
      // Without the runs from before nobody can tell which one is new.
      if (Array.isArray(before))
        followRun(job, new Set(before.map(({ id }) => id)));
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
          {!jobs?.length ? (
            <Typography typography="s2" color="text.secondary">
              {listWords(jobs, "No scheduled cron jobs configured.")}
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
                          label={`Last: ${RUN_WORDS[job.lastStatus] || job.lastStatus}`}
                        />
                      ) : null}
                      {nextRunWords(job) ? (
                        <Typography
                          typography="s3"
                          color="text.secondary"
                          data-testid={`cron-next-${job.id}`}
                        >
                          {nextRunWords(job)}
                        </Typography>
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
                            onClick={() => handleRunNow(job)}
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
                  {serverSays(job.note) ? (
                    <Typography
                      typography="s2"
                      color="text.secondary"
                      data-testid={`cron-note-${job.id}`}
                    >
                      {serverSays(job.note)}
                    </Typography>
                  ) : null}
                  {canManage && takesSecret(job) ? (
                    <CronSecretSelect
                      value={job.accessTokenSecret || ""}
                      onChange={(name) => handleSecret(job, name)}
                      disabled={pending}
                      testId={`cron-secret-${job.id}`}
                    />
                  ) : null}
                  {!canManage && job.accessTokenSecret ? (
                    <Typography typography="s2" color="text.secondary">
                      Access token from the secret {job.accessTokenSecret}
                    </Typography>
                  ) : null}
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
                            {runWords(r)}
                            {serverSays(r.reason) && (
                              <Box component="span" sx={{ display: "block", fontFamily: "inherit" }}>
                                {serverSays(r.reason)}
                              </Box>
                            )}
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
                alignItems: "flex-start",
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
              {canNameSecret(deployment, jobs) ? (
                <CronSecretSelect
                  value={secret}
                  onChange={setSecret}
                  disabled={pending}
                  testId="cron-secret-select"
                />
              ) : null}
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
  // Undefined while they are being read; null when they could not be read.
  const [hooks, setHooks] = useState(undefined);
  const [unavailable, setUnavailable] = useState(false);
  const [name, setName] = useState("");
  const [createdHook, setCreatedHook] = useState(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  // The server keeps no key for a hook: only the list tells of a lost answer.
  const [makeHook, noteHooks] = useMake(
    deployment.id,
    "hook",
    "Failed to create deploy hook.",
    { keepsKeys: false },
  );

  /** Gives the hooks, or null when they could not be read. */
  const load = async () => {
    if (typeof api?.listDeployHooks !== "function") return null;
    try {
      const listed = await api.listDeployHooks(deployment.id);
      const rows = Array.isArray(listed) ? listed : [];
      setHooks(rows);
      noteHooks(rows);
      setUnavailable(false);
      return rows;
    } catch (err) {
      if (!hooks && isFeatureUnavailable(err)) setUnavailable(true);
      else setError(errorText(err, "Failed to load deploy hooks."));
      setHooks((before) => before ?? null);
      return null;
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
    const input = { name: name.trim() };
    const { answer, error: failed } = await makeHook({
      input,
      send: (asked) => api.createDeployHook(deployment.id, asked),
      rows: hooks,
      read: load,
      like: (row) => row.name === input.name,
    });
    if (failed) {
      setError(failed);
    } else {
      setName("");
      setCreatedHook(answer ?? null);
      if (answer) {
        setNotice(
          "Deploy hook created. Copy its URL and token now; the token is shown once.",
        );
        await load();
      } else {
        setError(
          `There is now a deploy hook "${input.name}", but its address and token did not reach this page. If nobody else made it, it is yours: rotate it to get the address and a new token.`,
        );
      }
    }
    setPending(false);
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
      const reason = errorText(err, "Failed to rotate deploy hook.");
      setError(
        isUncertain(err) && !isNotSent(err)
          ? `${reason} The hook may have a new token all the same, and the one before does not work then. Rotate it again to get one that works.`
          : reason,
      );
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
          {!hooks?.length ? (
            <Typography typography="s2" color="text.secondary">
              {listWords(hooks, "No deploy hooks created yet.")}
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
                        ? `Last triggered ${absoluteTime(h.lastTriggeredAt)}`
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

/** Why a kind cannot be chosen, after its name in the list. */
const KIND_NOTE = {
  unavailable: " (not available)",
  unknown: " (not known)",
};

/** Choose where a rule goes; a subscription that cannot be listed is typed. */
function NotificationTarget({
  kind,
  choices,
  why,
  cutOff,
  ids,
  onChange,
  disabled,
}) {
  const { label } = NOTIFICATION_KINDS.find((row) => row.kind === kind);
  // The same list as long as nothing else is chosen: another one, drawn with
  // the page's next reading, would wipe what is being typed.
  const chosen = useMemo(
    () => (choices ?? []).filter(({ id }) => ids.includes(id)),
    [choices, ids],
  );
  if (kind === "webhook" && choices === null)
    return (
      <TextField
        size="small"
        label="Webhook subscription ID"
        value={ids[0] ?? ""}
        onChange={(e) => onChange([e.target.value])}
        disabled={disabled}
        sx={{ minWidth: 220, maxWidth: "100%" }}
      />
    );
  if (!choices?.length)
    return (
      <Typography
        typography="s2"
        color="text.secondary"
        sx={{ alignSelf: "center" }}
        data-testid="notification-no-target"
      >
        {why}
      </Typography>
    );
  const several = kind === "email";
  const full = several && ids.length >= MAX_MEMBERS;
  return (
    <Autocomplete
      multiple={several}
      disableCloseOnSelect={several}
      size="small"
      options={choices}
      value={several ? chosen : chosen[0] ?? null}
      onChange={(_, picked) =>
        onChange([].concat(picked ?? []).map(({ id }) => id))
      }
      isOptionEqualToValue={(option, value) => option.id === value.id}
      getOptionDisabled={({ id }) => full && !ids.includes(id)}
      disabled={disabled}
      noOptionsText={
        cutOff
          ? `Not among the first ${choices.length} names`
          : "No such name"
      }
      sx={{
        flex: "1 1 260px",
        // A long address stays inside the card.
        minWidth: 0,
        maxWidth: 480,
        // As high as the field beside it.
        "& .MuiInputBase-root.MuiInputBase-sizeSmall": { py: "2px" },
      }}
      renderInput={(params) => (
        <TextField
          {...params}
          label={several ? "Members" : label}
          helperText={
            [
              several &&
                (full
                  ? `Up to ${MAX_MEMBERS} members in one rule.`
                  : "Only members whose email address the server knows are listed."),
              cutOff && "The list ends here; there may be more.",
            ]
              .filter(Boolean)
              .join(" ") || undefined
          }
        />
      )}
    />
  );
}

NotificationTarget.propTypes = {
  kind: PropTypes.string.isRequired,
  choices: PropTypes.array,
  /** Said when there is nothing to choose. */
  why: PropTypes.string,
  cutOff: PropTypes.bool,
  ids: PropTypes.array.isRequired,
  onChange: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
};

/** The way to the page that connects Slack, or whom to ask, and another look. */
function SlackHelp({ targetKinds, canManage, looking, disabled, onLook }) {
  const { pathname, search } = useLocation();
  const isMissing = isSlackMissing(targetKinds);
  if (!canManage)
    return isMissing ? (
      <Typography
        typography="s2"
        color="text.secondary"
        data-testid="notification-slack-ask"
      >
        No Slack workspace is connected for these messages. Ask an owner or
        admin of the organization to connect one.
      </Typography>
    ) : null;
  if (!canSlackCome(targetKinds)) return null;
  const page = `${paths.dashboard.settings.deploymentSlack}?return_to=${encodeURIComponent(`${pathname}${search}`)}`;
  return (
    <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap" }}>
      <Button
        component={RouterLink}
        to={page}
        size="small"
        variant="outlined"
        color="inherit"
        data-testid="notification-slack-connect"
      >
        {isMissing ? "Connect Slack" : "See the Slack connection"}
      </Button>
      <Button
        size="small"
        color="inherit"
        disabled={looking || disabled}
        onClick={onLook}
        data-testid="notification-slack-look"
      >
        {looking ? "Looking…" : "Look for Slack channels again"}
      </Button>
    </Box>
  );
}

SlackHelp.propTypes = {
  targetKinds: PropTypes.array,
  canManage: PropTypes.bool.isRequired,
  looking: PropTypes.bool,
  disabled: PropTypes.bool,
  onLook: PropTypes.func.isRequired,
};

/** Whether a rule of the list is what was asked for. */
const isRuleLike = (input) => (rule) =>
  sameSet(rule.events, input.events) &&
  rule.slackChannelId === input.slackChannelId &&
  rule.notificationSubscriptionId === input.notificationSubscriptionId &&
  sameSet(rule.memberAccountIds, input.memberAccountIds);

function DeploymentNotificationsCard({ deployment, canManage }) {
  const api = useDeploymentsApi();
  // Undefined while it is being read; null when it could not be read.
  const [rules, setRules] = useState(undefined);
  const [subscriptions, setSubscriptions] = useState(undefined);
  const [targetKinds, setTargetKinds] = useState(null);
  const [unavailable, setUnavailable] = useState(false);
  const [chosenKind, setChosenKind] = useState(null);
  const [targetIds, setTargetIds] = useState([]);
  const [events, setEvents] = useState(["failed", "rolled_back"]);
  const [looking, setLooking] = useState(false);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const [makeRule, noteRules] = useMake(
    deployment.id,
    "notify",
    "Failed to add notification rule.",
  );

  // The list is read again after a change, and an older answer can still come
  // after that one: only the latest reading counts.
  const reading = useRef(0);
  /** Gives the rules, or null when they could not be read. */
  const loadRules = async ({ quiet = false } = {}) => {
    reading.current += 1;
    const mine = reading.current;
    try {
      const res = await api.listNotifications(deployment.id);
      if (mine !== reading.current) return null;
      const rows = Array.isArray(res?.rules) ? res.rules : [];
      setRules(rows);
      noteRules(rows);
      setTargetKinds(res?.targetKinds ?? null);
      setUnavailable(false);
      return rows;
    } catch (err) {
      if (mine !== reading.current) return null;
      if (!rules && isFeatureUnavailable(err)) setUnavailable(true);
      else if (!quiet)
        setError(errorText(err, "Failed to load notification rules."));
      setRules((before) => before ?? null);
      return null;
    }
  };
  // Without the list its ID can still be typed.
  const loadSubscriptions = async () => {
    const listed =
      typeof api.listAlertNotificationTargets === "function"
        ? await api
            .listAlertNotificationTargets(deployment.id)
            .catch(() => null)
        : null;
    setSubscriptions(Array.isArray(listed) ? listed : null);
  };
  // Each is shown as soon as it is there: the rules do not wait for names.
  const load = async () => {
    if (typeof api?.listNotifications !== "function") return;
    await Promise.all([loadRules(), loadSubscriptions()]);
  };

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [api, deployment.id]);

  // Slack is connected on another page, perhaps in another tab: whoever comes
  // back to this one finds the channels without loading it again.
  const slackCanCome = canManage && canSlackCome(targetKinds);
  const look = async ({ quiet = false } = {}) => {
    setLooking(true);
    if (!quiet) setError("");
    await loadRules({ quiet });
    setLooking(false);
  };
  const latestLook = useRef(look);
  latestLook.current = look;
  const isBusyHere = looking || pending;
  useEffect(() => {
    if (!slackCanCome || isBusyHere) return undefined;
    const onFocus = () => latestLook.current({ quiet: true });
    window.addEventListener("focus", onFocus);
    return () => window.removeEventListener("focus", onFocus);
  }, [slackCanCome, isBusyHere]);

  const toggleEvent = (ev) => {
    setEvents((prev) =>
      prev.includes(ev) ? prev.filter((item) => item !== ev) : [...prev, ev],
    );
  };

  const choices = useMemo(
    () => notificationChoices(targetKinds, subscriptions),
    [targetKinds, subscriptions],
  );
  const kind =
    chosenKind ??
    NOTIFICATION_KINDS.find((row) => choices[row.kind]?.length)?.kind ??
    "webhook";
  const loaded = rules !== undefined && subscriptions !== undefined;
  // A subscription that cannot be listed can be typed.
  const nothingToChoose = (to) =>
    to === "webhook" ? choices.webhook?.length === 0 : !choices[to]?.length;
  const nobody = NOTIFICATION_KINDS.every((row) => nothingToChoose(row.kind));
  const states = NOTIFICATION_KINDS.map((row) => ({
    ...row,
    state: kindState(targetKinds, row.kind),
  }));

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
    const { answer, error: failed } = await makeRule({
      input: payload,
      send: (asked, idempotencyKey) =>
        api.createNotification(deployment.id, asked, { idempotencyKey }),
      rows: rules,
      read: loadRules,
      like: isRuleLike(payload),
    });
    if (failed) {
      setError(failed);
    } else {
      setTargetIds([]);
      setNotice("Deployment notification rule added.");
      if (answer) await load();
    }
    setPending(false);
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
          {rules === undefined ? (
            <Typography
              typography="s2"
              color="text.secondary"
              data-testid="notification-rules-loading"
            >
              Loading notification rules…
            </Typography>
          ) : null}
          {rules?.length === 0 ? (
            <Typography typography="s2" color="text.secondary">
              No notification rules configured.
            </Typography>
          ) : null}
          {rules?.length > 0 ? (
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
                    {notificationName(r, targetKinds, choices)}
                    {whyNobodyIsTold(r, targetKinds) ? (
                      <Typography
                        component="span"
                        typography="s3"
                        color="error.main"
                        sx={{ display: "block" }}
                        data-testid={`notification-not-told-${r.id}`}
                      >
                        {whyNobodyIsTold(r, targetKinds)}
                      </Typography>
                    ) : null}
                  </Typography>
                  {canManage ? (
                    <DangerButton
                      title="Remove this notification?"
                      description={`${notificationName(r, targetKinds, choices)}. Nobody is told about these events through it any more.`}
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
          ) : null}
          {canManage && loaded && nobody ? (
            <Typography
              typography="s2"
              color="text.secondary"
              data-testid="notification-nobody"
            >
              {nothingToChooseWords(targetKinds, rules)}
            </Typography>
          ) : null}
          {loaded ? (
            <SlackHelp
              targetKinds={targetKinds}
              canManage={canManage}
              looking={looking}
              disabled={pending}
              onLook={() => look()}
            />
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
                  {states.map(({ kind: to, label, state }) => (
                    <MenuItem key={to} value={to} disabled={state !== "ready"}>
                      {label}
                      {KIND_NOTE[state]}
                    </MenuItem>
                  ))}
                </TextField>
                <NotificationTarget
                  key={kind}
                  kind={kind}
                  choices={choices[kind]}
                  why={whyNothing(targetKinds, kind)}
                  cutOff={isCutOff(targetKinds, kind, subscriptions)}
                  ids={targetIds}
                  onChange={(ids) => {
                    // Another kind that comes later does not take its place.
                    setChosenKind(kind);
                    setTargetIds(ids);
                  }}
                  disabled={pending}
                />
              </Box>
              {whyNotOffered(targetKinds) ? (
                <Typography
                  typography="s3"
                  color="text.secondary"
                  data-testid="notification-not-offered"
                >
                  {whyNotOffered(targetKinds)}
                </Typography>
              ) : null}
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
                  disabled={pending || nothingToChoose(kind)}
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
