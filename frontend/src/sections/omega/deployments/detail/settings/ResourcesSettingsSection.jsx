import React, { useEffect, useReducer, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import FormControlLabel from "@mui/material/FormControlLabel";
import MenuItem from "@mui/material/MenuItem";
import Switch from "@mui/material/Switch";
import Table from "@mui/material/Table";
import TableBody from "@mui/material/TableBody";
import TableCell from "@mui/material/TableCell";
import TableHead from "@mui/material/TableHead";
import TableRow from "@mui/material/TableRow";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import { useDeploymentsApi } from "../../api/DeploymentsApiContext";
import {
  LOG_RETENTION_DAYS,
  splitCommandLine,
} from "../../api/deploymentSettingsApi";
import { newIdempotencyKey } from "../../api/idempotency";
import { isBusy } from "../../lib/format";
import {
  DangerButton,
  FeedbackBanners,
  MONO_FONT,
  RoleReadOnlyNotice,
  SettingsCard,
  Unread,
  errorText,
  formatBytes,
  formatUsdMicros,
  isFeatureUnavailable,
  metadataVersionOf,
} from "./SettingsPrimitives";

function ComputeSizeCard({ deployment, canManage, onUpdated }) {
  const api = useDeploymentsApi();
  const [sizes, setSizes] = useState(null);
  const [tries, readAgain] = useReducer((n) => n + 1, 0);
  const [selected, setSelected] = useState(deployment.size || "");
  const [unavailable, setUnavailable] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    setSelected(deployment.size || "");
  }, [deployment.id, deployment.size]);

  useEffect(() => {
    let cancelled = false;
    if (typeof api?.listSizes !== "function") return undefined;
    setError("");
    api
      .listSizes()
      .then((rows) => {
        if (!cancelled) setSizes(Array.isArray(rows) ? rows : []);
      })
      .catch((err) => {
        if (cancelled) return;
        if (isFeatureUnavailable(err)) setUnavailable(true);
        else setError(errorText(err, "Failed to load the sizes."));
      });
    return () => {
      cancelled = true;
    };
  }, [api, tries]);

  const handleSave = async () => {
    if (!deployment.liveRevision || typeof api?.changeSize !== "function") return;
    if (!selected) return;
    setSaving(true);
    setError("");
    setNotice("");
    try {
      const updated = await api.changeSize(
        deployment.id,
        deployment.liveRevision,
        { size: selected },
        { idempotencyKey: newIdempotencyKey("size") },
      );
      setNotice(`Requested size "${selected}"; a new revision is deploying.`);
      onUpdated?.(updated);
    } catch (err) {
      setError(errorText(err, "Failed to update deployment size."));
    } finally {
      setSaving(false);
    }
  };

  return (
    <SettingsCard
      title="Compute size"
      description="CPU and memory allocated to each replica. Changing size starts a new revision."
      testId="settings-compute-size"
    >
      {unavailable ? (
        <Typography typography="s2" color="text.secondary">
          Custom compute sizes are not enabled for this workspace.
        </Typography>
      ) : !sizes?.length ? (
        <Typography typography="s2" color="text.secondary">
          Current size: {deployment.size || "Default"}
        </Typography>
      ) : (
        <Box sx={{ display: "flex", gap: 1.5, flexWrap: "wrap", alignItems: "center" }}>
          <TextField
            select
            size="small"
            label="Replica size"
            value={selected}
            onChange={(e) => setSelected(e.target.value)}
            disabled={!canManage || saving || !deployment.liveRevision}
            inputProps={{ "data-testid": "compute-size-select" }}
            sx={{ minWidth: 220 }}
          >
            {sizes.map((opt) => (
              <MenuItem key={opt.id} value={opt.id} disabled={!opt.available}>
                {opt.id} ({opt.cpus} vCPU · {opt.memoryMiB} MiB)
              </MenuItem>
            ))}
          </TextField>
          <Button
            size="small"
            variant="contained"
            disabled={
              !canManage ||
              saving ||
              !selected ||
              selected === deployment.size ||
              !deployment.liveRevision ||
              isBusy(deployment.status)
            }
            onClick={handleSave}
            data-testid="compute-size-save"
          >
            {saving ? "Applying…" : "Apply size"}
          </Button>
        </Box>
      )}
      <FeedbackBanners
        error={error}
        notice={notice}
        onRefresh={sizes ? undefined : readAgain}
        testIdPrefix="compute-size"
      />
    </SettingsCard>
  );
}

ComputeSizeCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onUpdated: PropTypes.func,
};

function PersistentVolumesCard({ deployment, canManage }) {
  const api = useDeploymentsApi();
  // Undefined while they are being read; null when they could not be read.
  const [volumes, setVolumes] = useState(undefined);
  const [unavailable, setUnavailable] = useState(false);
  const [mountPath, setMountPath] = useState("/data");
  const [sizeGiB, setSizeGiB] = useState("10");
  const [growMap, setGrowMap] = useState({});
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const load = async () => {
    if (typeof api?.listVolumes !== "function") return;
    setError("");
    try {
      const rows = await api.listVolumes(deployment.id);
      setVolumes(Array.isArray(rows) ? rows : []);
      setUnavailable(false);
    } catch (err) {
      if (!volumes && isFeatureUnavailable(err)) setUnavailable(true);
      else setError(errorText(err, "Failed to load persistent volumes."));
      setVolumes((before) => before ?? null);
    }
  };

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [api, deployment.id]);

  const handleAttach = async () => {
    if (typeof api?.attachVolume !== "function") return;
    const gib = Number(sizeGiB);
    if (!mountPath.trim().startsWith("/") || !Number.isSafeInteger(gib) || gib < 1) {
      setError("Provide an absolute mount path (e.g. /data) and integer size in GiB.");
      return;
    }
    setPending(true);
    setError("");
    setNotice("");
    try {
      await api.attachVolume(
        deployment.id,
        { mountPath: mountPath.trim(), sizeBytes: gib * 1024 ** 3 },
        { idempotencyKey: newIdempotencyKey("vol-attach") },
      );
      setNotice(`Attached ${gib} GiB volume at ${mountPath.trim()}.`);
      await load();
    } catch (err) {
      setError(errorText(err, "Failed to attach volume."));
    } finally {
      setPending(false);
    }
  };

  const handleGrow = async (vol) => {
    if (typeof api?.growVolume !== "function") return;
    const targetGiB = Number(growMap[vol.id]);
    if (!Number.isSafeInteger(targetGiB) || targetGiB * 1024 ** 3 <= vol.sizeBytes) {
      setError("Enter a larger integer size in GiB than the current volume size.");
      return;
    }
    setPending(true);
    setError("");
    setNotice("");
    try {
      await api.growVolume(
        deployment.id,
        vol.id,
        { sizeBytes: targetGiB * 1024 ** 3 },
        { idempotencyKey: newIdempotencyKey("vol-grow") },
      );
      setNotice(`Requested growth of ${vol.mountPath} to ${targetGiB} GiB.`);
      await load();
    } catch (err) {
      setError(errorText(err, "Failed to grow volume."));
    } finally {
      setPending(false);
    }
  };

  return (
    <SettingsCard
      title="Persistent volumes"
      description="Attach durable storage mounted into deployment replicas and grow capacity online."
      testId="settings-volumes"
    >
      {unavailable ? (
        <Typography typography="s2" color="text.secondary">
          Persistent volumes are not configured for this workspace.
        </Typography>
      ) : !volumes ? (
        <Unread error={error} />
      ) : (
        <>
          {volumes.length === 0 ? (
            <Typography typography="s2" color="text.secondary">
              No persistent volumes attached.
            </Typography>
          ) : (
            <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
              {volumes.map((vol) => (
                <Box
                  key={vol.id}
                  data-testid={`volume-row-${vol.id}`}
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
                    <Typography typography="s2" sx={{ fontFamily: MONO_FONT, fontWeight: 600 }}>
                      {vol.mountPath}
                    </Typography>
                    <Typography typography="s3" color="text.secondary">
                      {formatBytes(vol.sizeBytes)}
                      {vol.usedBytes !== null && vol.usedBytes !== undefined
                        ? ` (${formatBytes(vol.usedBytes)} used)`
                        : ""}{" "}
                      · {vol.state}
                    </Typography>
                  </Box>
                  {canManage ? (
                    <Box sx={{ display: "flex", gap: 1, alignItems: "center" }}>
                      <TextField
                        size="small"
                        type="number"
                        label="Grow to (GiB)"
                        value={growMap[vol.id] ?? ""}
                        onChange={(e) =>
                          setGrowMap((prev) => ({ ...prev, [vol.id]: e.target.value }))
                        }
                        inputProps={{ min: 1, "data-testid": `volume-grow-input-${vol.id}` }}
                        sx={{ width: 130 }}
                      />
                      <Button
                        size="small"
                        variant="outlined"
                        color="inherit"
                        disabled={pending}
                        onClick={() => handleGrow(vol)}
                        data-testid={`volume-grow-btn-${vol.id}`}
                      >
                        Grow
                      </Button>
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
                label="Mount path"
                value={mountPath}
                onChange={(e) => setMountPath(e.target.value)}
                disabled={pending}
                inputProps={{ "data-testid": "volume-mount-input" }}
              />
              <TextField
                size="small"
                type="number"
                label="Size (GiB)"
                value={sizeGiB}
                onChange={(e) => setSizeGiB(e.target.value)}
                disabled={pending}
                inputProps={{ min: 1, "data-testid": "volume-size-input" }}
                sx={{ width: 120 }}
              />
              <Button
                size="small"
                variant="contained"
                disabled={pending}
                onClick={handleAttach}
                data-testid="volume-attach-btn"
              >
                {pending ? "Attaching…" : "Attach volume"}
              </Button>
            </Box>
          ) : null}
        </>
      )}
      <FeedbackBanners
        error={error}
        notice={notice}
        onRefresh={volumes ? undefined : load}
        testIdPrefix="volumes"
      />
    </SettingsCard>
  );
}

PersistentVolumesCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
};

function RunLimitsAndLogRetentionCard({ deployment, canManage, onUpdated }) {
  const api = useDeploymentsApi();
  const [limitsEnabled, setLimitsEnabled] = useState(Boolean(deployment.runLimits));
  const [perReplica, setPerReplica] = useState(
    String(deployment.runLimits?.perReplica ?? 10),
  );
  const [queueDepth, setQueueDepth] = useState(
    String(deployment.runLimits?.queueDepth ?? 50),
  );
  const [logDays, setLogDays] = useState(
    deployment.logRetentionDays == null ? "forever" : String(deployment.logRetentionDays),
  );
  // A replica was told at its start how many runs it takes at once. A larger
  // number that is saved later waits for the next one.
  const takes = deployment.callsPerCopy;
  const waitsForRestart = deployment.runLimits?.perReplica > takes;
  const [savingLimits, setSavingLimits] = useState(false);
  const [savingRetention, setSavingRetention] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    setLimitsEnabled(Boolean(deployment.runLimits));
    if (deployment.runLimits) {
      setPerReplica(String(deployment.runLimits.perReplica));
      setQueueDepth(String(deployment.runLimits.queueDepth));
    }
    setLogDays(
      deployment.logRetentionDays == null ? "forever" : String(deployment.logRetentionDays),
    );
  }, [deployment.id, deployment.logRetentionDays, deployment.runLimits]);

  const handleSaveRunLimits = async () => {
    if (typeof api?.updateRunLimits !== "function") return;
    let runLimits = null;
    if (limitsEnabled) {
      const pr = Number(perReplica);
      const qd = Number(queueDepth);
      if (
        !Number.isSafeInteger(pr) ||
        pr < 1 ||
        pr > 1000 ||
        !Number.isSafeInteger(qd) ||
        qd < 0 ||
        qd > 10000
      ) {
        setError("Per-replica concurrency must be 1–1000 and queue depth 0–10000.");
        return;
      }
      runLimits = { perReplica: pr, queueDepth: qd };
    }
    setSavingLimits(true);
    setError("");
    setNotice("");
    try {
      await api.updateRunLimits(
        deployment.id,
        { runLimits },
        { idempotencyKey: newIdempotencyKey("runlim") },
      );
      setNotice(limitsEnabled ? "Run limits saved." : "Run limits cleared.");
      onUpdated?.();
    } catch (err) {
      setError(errorText(err, "Failed to update run limits."));
    } finally {
      setSavingLimits(false);
    }
  };

  const handleSaveLogRetention = async () => {
    if (typeof api?.updateLogRetention !== "function") return;
    const value = logDays === "forever" ? null : Number(logDays);
    setSavingRetention(true);
    setError("");
    setNotice("");
    try {
      await api.updateLogRetention(
        deployment.id,
        { logRetentionDays: value },
        { idempotencyKey: newIdempotencyKey("logret") },
      );
      setNotice(
        value === null
          ? "Log retention set to keep forever."
          : `Log retention set to ${value} days.`,
      );
      onUpdated?.();
    } catch (err) {
      setError(errorText(err, "Failed to update log retention."));
    } finally {
      setSavingRetention(false);
    }
  };

  return (
    <Box
      sx={{
        display: "grid",
        gridTemplateColumns: { xs: "1fr", lg: "1fr 1fr" },
        gap: 2,
      }}
    >
      <SettingsCard
        title="Run concurrency & queue limits"
        description="Cap concurrent runs per replica and maximum queued requests."
        testId="settings-run-limits"
      >
        <FormControlLabel
          control={
            <Switch
              checked={limitsEnabled}
              disabled={!canManage || savingLimits}
              onChange={(e) => setLimitsEnabled(e.target.checked)}
              inputProps={{ "data-testid": "run-limits-toggle" }}
            />
          }
          label="Enforce per-replica run limits"
        />
        {limitsEnabled ? (
          <>
            <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap" }}>
              <TextField
                size="small"
                type="number"
                label="Runs / replica (1–1000)"
                value={perReplica}
                onChange={(e) => setPerReplica(e.target.value)}
                disabled={!canManage || savingLimits}
                inputProps={{ min: 1, max: 1000, "data-testid": "run-limits-per-replica" }}
              />
              <TextField
                size="small"
                type="number"
                label="Queue depth (0–10000)"
                value={queueDepth}
                onChange={(e) => setQueueDepth(e.target.value)}
                disabled={!canManage || savingLimits}
                inputProps={{ min: 0, max: 10000, "data-testid": "run-limits-queue-depth" }}
              />
            </Box>
            {waitsForRestart ? (
              <Typography typography="s3" color="text.secondary">
                Each replica takes {takes} runs at once until the next restart or
                new version. Calls over that wait in the queue.
              </Typography>
            ) : null}
          </>
        ) : null}
        <Box>
          <Button
            size="small"
            variant="contained"
            disabled={!canManage || savingLimits}
            onClick={handleSaveRunLimits}
            data-testid="run-limits-save"
          >
            {savingLimits ? "Saving…" : "Save run limits"}
          </Button>
        </Box>
      </SettingsCard>

      <SettingsCard
        title="Log retention"
        description="Automatically prune retained deployment build and runtime logs after a fixed window."
        testId="settings-log-retention"
      >
        <TextField
          select
          size="small"
          label="Retention period"
          value={logDays}
          onChange={(e) => setLogDays(e.target.value)}
          disabled={!canManage || savingRetention}
          inputProps={{ "data-testid": "log-retention-select" }}
          sx={{ maxWidth: 240 }}
        >
          <MenuItem value="forever">Keep forever</MenuItem>
          {LOG_RETENTION_DAYS.map((d) => (
            <MenuItem key={d} value={String(d)}>
              {d} days
            </MenuItem>
          ))}
        </TextField>
        <Box>
          <Button
            size="small"
            variant="contained"
            disabled={!canManage || savingRetention}
            onClick={handleSaveLogRetention}
            data-testid="log-retention-save"
          >
            {savingRetention ? "Saving…" : "Save log retention"}
          </Button>
        </Box>
      </SettingsCard>

      {error || notice ? (
        <Box sx={{ gridColumn: "1 / -1" }}>
          <FeedbackBanners error={error} notice={notice} testIdPrefix="limits-retention" />
        </Box>
      ) : null}
    </Box>
  );
}

RunLimitsAndLogRetentionCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onUpdated: PropTypes.func,
};

/** What the state of the limit means for the app. "ok" and "none" need no words. */
const SPEND_STATE_WORDS = {
  near: "This app has used 80% or more of its monthly model spend limit. New starts get only what is left.",
  reached:
    "The monthly model spend limit is reached. A new start of the app gets no model access until next month (UTC) or until the limit is raised.",
  unavailable:
    "This month's model spend could not be read. Until it can be read, a new start of the app gets no model access.",
};

/** Access to models is given only when the app starts, so room under the limit alone does not bring it back. */
const NO_MODEL_ACCESS =
  "The running app has no model access: this limit left it without when it started, or it has used up what it was given. When there is room under the limit, restart the app to give it model access again.";

/** `modelAccess: false`: this server gives apps no access to models, so a limit would hold nothing. An older server does not say. */
const NO_ACCESS_ON_THIS_SERVER =
  "This server gives apps no model access, so there is no spend to limit. If this app calls a model, it needs a model key of its own: add it under Environment & Groups, for example OPENAI_API_KEY.";

function ModelSpendLimitCard({ deployment, canManage }) {
  const api = useDeploymentsApi();
  const [view, setView] = useState(null);
  const [tries, readAgain] = useReducer((n) => n + 1, 0);
  const [usdInput, setUsdInput] = useState("");
  const [unavailable, setUnavailable] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    let cancelled = false;
    if (typeof api?.getModelSpendLimit !== "function") return undefined;
    setError("");
    api
      .getModelSpendLimit(deployment.id)
      .then((res) => {
        if (cancelled) return;
        setView(res ?? {});
        setUsdInput(
          res?.monthlyLimitMicros
            ? String(res.monthlyLimitMicros / 1_000_000)
            : "",
        );
      })
      .catch((err) => {
        if (cancelled) return;
        if (isFeatureUnavailable(err)) setUnavailable(true);
        else setError(errorText(err, "Failed to load model spend limit."));
      });
    return () => {
      cancelled = true;
    };
  }, [api, deployment.id, tries]);

  const handleSave = async (clear = false) => {
    if (typeof api?.setModelSpendLimit !== "function") return;
    let monthlyLimitMicros = null;
    if (!clear) {
      const usd = Number(usdInput);
      if (!Number.isFinite(usd) || usd <= 0 || usd > 1_000_000) {
        setError("Enter a positive monthly USD limit (up to $1,000,000).");
        return;
      }
      monthlyLimitMicros = Math.round(usd * 1_000_000);
    }
    setSaving(true);
    setError("");
    setNotice("");
    try {
      const updated = await api.setModelSpendLimit(deployment.id, {
        monthlyLimitMicros,
      });
      setView(updated);
      if (clear) setUsdInput("");
      setNotice(
        clear
          ? "Monthly model spend limit removed."
          : `Monthly model spend limit set to ${formatUsdMicros(monthlyLimitMicros)}.`,
      );
    } catch (err) {
      setError(errorText(err, "Failed to save model spend limit."));
    } finally {
      setSaving(false);
    }
  };

  const removeLimit = view?.monthlyLimitMicros ? (
    <DangerButton
      title="Remove the monthly limit?"
      description={
        view.modelAccess === false
          ? "It limits nothing while this server gives apps no model access."
          : `What ${deployment.name} spends on models is no longer stopped at ${formatUsdMicros(view.monthlyLimitMicros)} a month.`
      }
      color="inherit"
      disabled={!canManage || saving}
      onConfirm={() => handleSave(true)}
      testId="model-spend-limit-clear"
    >
      Remove limit
    </DangerButton>
  ) : null;

  return (
    <SettingsCard
      title="Monthly model spend limit"
      description="Cap calendar-month (UTC) model gateway spend attributed to this deployment."
      testId="settings-model-spend-limit"
    >
      {unavailable ? (
        <Typography typography="s2" color="text.secondary">
          Model spend limits are not enabled on this server.
        </Typography>
      ) : !view ? (
        <Unread error={error} />
      ) : view.modelAccess === false ? (
        <>
          <Typography
            typography="s2"
            color="text.secondary"
            data-testid="model-spend-limit-no-access"
          >
            {NO_ACCESS_ON_THIS_SERVER}
          </Typography>
          {removeLimit ? (
            <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap", alignItems: "center" }}>
              <Typography typography="s2" color="text.secondary">
                A limit of {formatUsdMicros(view.monthlyLimitMicros)} a month is
                stored. It limits nothing here.
              </Typography>
              {removeLimit}
            </Box>
          ) : null}
        </>
      ) : (
        <>
          {view.state ? (
            <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap", alignItems: "center" }}>
              <Chip
                size="small"
                variant="outlined"
                color={
                  view.state === "reached"
                    ? "error"
                    : view.state === "near"
                      ? "warning"
                      : "default"
                }
                label={`Status: ${view.state}`}
              />
              {view.spentThisMonthMicros !== null &&
              view.spentThisMonthMicros !== undefined ? (
                <Typography typography="s2" color="text.secondary">
                  Spent this month: {formatUsdMicros(view.spentThisMonthMicros)}
                </Typography>
              ) : null}
            </Box>
          ) : null}
          {SPEND_STATE_WORDS[view.state] ? (
            <Typography typography="s3" color="text.secondary">
              {SPEND_STATE_WORDS[view.state]}
            </Typography>
          ) : null}
          {view.restartNeeded ? (
            <Typography
              typography="s2"
              color="error.main"
              role="status"
              data-testid="model-spend-limit-restart"
            >
              {NO_MODEL_ACCESS}
            </Typography>
          ) : null}
          <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap", alignItems: "center" }}>
            <TextField
              size="small"
              type="number"
              label="Monthly cap (USD)"
              placeholder="250"
              value={usdInput}
              onChange={(e) => setUsdInput(e.target.value)}
              disabled={!canManage || saving}
              inputProps={{ min: 0.01, step: "any", "data-testid": "model-spend-limit-input" }}
            />
            <Button
              size="small"
              variant="contained"
              disabled={!canManage || saving}
              onClick={() => handleSave(false)}
              data-testid="model-spend-limit-save"
            >
              {saving ? "Saving…" : "Save limit"}
            </Button>
            {removeLimit}
          </Box>
        </>
      )}
      <FeedbackBanners
        error={error}
        notice={notice}
        onRefresh={view ? undefined : readAgain}
        testIdPrefix="model-spend-limit"
      />
    </SettingsCard>
  );
}

ModelSpendLimitCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
};

/** The server wants a sign-in of its own, which a session from here never has. */
const NOT_FROM_HERE =
  "This server runs commands only for somebody who signed in to it directly, so none can be run from here.";

function BuildAndExecCard({ deployment, canManage, onUpdated }) {
  const api = useDeploymentsApi();
  // Said by the server only to somebody whose command it would run.
  const runsCommands = deployment.exec?.available === true;
  const existingPre = deployment.preDeploy || null;
  const [preCmd, setPreCmd] = useState(
    Array.isArray(existingPre?.command) ? existingPre.command.join(" ") : "",
  );
  const [preTimeout, setPreTimeout] = useState(
    String(existingPre?.timeoutSeconds ?? 600),
  );
  const [regScope, setRegScope] = useState(deployment.privateRegistry?.scope ?? "");
  const [regHost, setRegHost] = useState(deployment.privateRegistry?.host ?? "");
  const [regCred, setRegCred] = useState(
    deployment.privateRegistry?.credentialName ?? "",
  );
  const [execCmd, setExecCmd] = useState("");
  const [execReplica, setExecReplica] = useState("");
  const [execOutput, setExecOutput] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    const cur = deployment.preDeploy || null;
    setPreCmd(Array.isArray(cur?.command) ? cur.command.join(" ") : "");
    setPreTimeout(String(cur?.timeoutSeconds ?? 600));
    setRegScope(deployment.privateRegistry?.scope ?? "");
    setRegHost(deployment.privateRegistry?.host ?? "");
    setRegCred(deployment.privateRegistry?.credentialName ?? "");
  }, [deployment.id, deployment.preDeploy, deployment.privateRegistry]);

  const handleSavePreDeploy = async (clear = false) => {
    if (typeof api?.updatePreDeploy !== "function") return;
    let preDeploy = null;
    if (!clear) {
      const argv = splitCommandLine(preCmd);
      const timeoutSeconds = Number(preTimeout);
      if (!argv) {
        setError("Enter a valid pre-deploy command (close all quotes).");
        return;
      }
      if (
        !Number.isSafeInteger(timeoutSeconds) ||
        timeoutSeconds < 10 ||
        timeoutSeconds > 1800
      ) {
        setError("Pre-deploy timeout must be 10–1800 seconds.");
        return;
      }
      preDeploy = { command: argv, timeoutSeconds };
    }
    setPending(true);
    setError("");
    setNotice("");
    try {
      const updated = await api.updatePreDeploy(
        deployment.id,
        {
          expectedVersion: metadataVersionOf(deployment),
          preDeploy,
        },
        { idempotencyKey: newIdempotencyKey("predeploy") },
      );
      if (clear) setPreCmd("");
      setNotice(
        clear ? "Pre-deploy command removed." : "Pre-deploy command saved.",
      );
      onUpdated?.(updated);
    } catch (err) {
      setError(errorText(err, "Failed to update pre-deploy command."));
    } finally {
      setPending(false);
    }
  };

  const handleClearCache = async () => {
    if (typeof api?.clearBuildCache !== "function") return;
    setPending(true);
    setError("");
    setNotice("");
    try {
      const res = await api.clearBuildCache(
        deployment.id,
        { expectedRevision: deployment.liveRevision ?? null },
        { idempotencyKey: newIdempotencyKey("cache-clear") },
      );
      setNotice(
        `Build cache cleared (${res?.dependencyImages ?? 0} images, ${res?.fetchCacheEntries ?? 0} fetch entries).`,
      );
    } catch (err) {
      setError(errorText(err, "Failed to clear build cache."));
    } finally {
      setPending(false);
    }
  };

  const handleSavePrivateRegistry = async (clear = false) => {
    if (typeof api?.updatePrivateRegistry !== "function") return;
    let privateRegistry = null;
    if (!clear) {
      if (!regScope.trim() || !regHost.trim() || !regCred.trim()) {
        setError("Scope, registry host, and vault credential name are required.");
        return;
      }
      privateRegistry = {
        scope: regScope.trim(),
        host: regHost.trim(),
        credentialName: regCred.trim(),
      };
    }
    setPending(true);
    setError("");
    setNotice("");
    try {
      const updated = await api.updatePrivateRegistry(
        deployment.id,
        { privateRegistry },
        { idempotencyKey: newIdempotencyKey("registry") },
      );
      if (clear) {
        setRegScope("");
        setRegHost("");
        setRegCred("");
      }
      setNotice(
        clear
          ? "Private registry binding cleared."
          : "Private registry binding saved.",
      );
      onUpdated?.(updated);
    } catch (err) {
      setError(errorText(err, "Failed to update private registry binding."));
    } finally {
      setPending(false);
    }
  };

  const handleRunCommand = async () => {
    if (typeof api?.runCommand !== "function") return;
    const argv = splitCommandLine(execCmd);
    if (!argv) {
      setError("Enter a valid command to run on a replica.");
      return;
    }
    setPending(true);
    setError("");
    setNotice("");
    setExecOutput("");
    try {
      const res = await api.runCommand(
        deployment.id,
        {
          argv,
          ...(execReplica.trim() !== "" ? { replica: Number(execReplica) } : {}),
        },
        { idempotencyKey: newIdempotencyKey("exec") },
      );
      setExecOutput(
        typeof res?.raw === "string" ? res.raw : JSON.stringify(res, null, 2),
      );
      setNotice("Command finished.");
    } catch (err) {
      setError(
        err?.code === "reauth_required"
          ? NOT_FROM_HERE
          : errorText(err, "Failed to run command on replica."),
      );
    } finally {
      setPending(false);
    }
  };

  return (
    <SettingsCard
      title={
        runsCommands
          ? "Build, private registry & one-off command"
          : "Build & private registry"
      }
      description={
        runsCommands
          ? "Configure pre-deploy hooks, clear cached build layers, bind a private npm registry, or run a one-off diagnostic command."
          : "Configure pre-deploy hooks, clear cached build layers, or bind a private npm registry."
      }
      testId="settings-build-exec"
    >
      <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
        <Typography typography="s2" fontWeight={600}>
          Pre-deploy command
        </Typography>
        <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap", alignItems: "center" }}>
          <TextField
            size="small"
            label="Command"
            placeholder="npm run migrate"
            value={preCmd}
            onChange={(e) => setPreCmd(e.target.value)}
            disabled={!canManage || pending}
            inputProps={{
              "data-testid": "pre-deploy-cmd-input",
              style: { fontFamily: MONO_FONT },
            }}
            sx={{ flexGrow: 1, minWidth: 220 }}
          />
          <TextField
            size="small"
            type="number"
            label="Timeout (10–1800s)"
            value={preTimeout}
            onChange={(e) => setPreTimeout(e.target.value)}
            disabled={!canManage || pending}
            inputProps={{ min: 10, max: 1800, "data-testid": "pre-deploy-timeout-input" }}
            sx={{ width: 160 }}
          />
          <Button
            size="small"
            variant="contained"
            disabled={!canManage || pending}
            onClick={() => handleSavePreDeploy(false)}
            data-testid="pre-deploy-save"
          >
            Save hook
          </Button>
          {existingPre ? (
            <DangerButton
              title="Turn off the pre-deploy command?"
              description="The next deploys go live without running it first. The command is not kept: to turn it on again, enter it again."
              color="inherit"
              disabled={!canManage || pending}
              onConfirm={() => handleSavePreDeploy(true)}
              testId="pre-deploy-clear"
            >
              Turn off
            </DangerButton>
          ) : null}
        </Box>

        <Box
          sx={{
            pt: 1.5,
            borderTop: "1px solid",
            borderColor: "divider",
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            flexWrap: "wrap",
            gap: 1,
          }}
        >
          <Box>
            <Typography typography="s2" fontWeight={600}>
              Build cache
            </Typography>
            <Typography typography="s3" color="text.secondary">
              Packages kept from earlier builds. Without them the next deploy
              fetches everything again and takes longer. What runs now stays.
            </Typography>
          </Box>
          <Button
            size="small"
            variant="outlined"
            color="warning"
            disabled={!canManage || pending}
            onClick={handleClearCache}
            data-testid="build-cache-clear-btn"
          >
            Clear build cache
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
            Private package registry
          </Typography>
          <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap" }}>
            <TextField
              size="small"
              label="Scope"
              placeholder="@acme"
              value={regScope}
              onChange={(e) => setRegScope(e.target.value)}
              disabled={!canManage || pending}
              inputProps={{ "data-testid": "private-registry-scope" }}
            />
            <TextField
              size="small"
              label="Registry host"
              placeholder="npm.pkg.github.com"
              value={regHost}
              onChange={(e) => setRegHost(e.target.value)}
              disabled={!canManage || pending}
              inputProps={{ "data-testid": "private-registry-host" }}
            />
            <TextField
              size="small"
              label="Vault credential name"
              placeholder="NPM_REGISTRY_TOKEN"
              value={regCred}
              onChange={(e) => setRegCred(e.target.value)}
              disabled={!canManage || pending}
              inputProps={{ "data-testid": "private-registry-cred" }}
            />
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled={!canManage || pending}
              onClick={() => handleSavePrivateRegistry(false)}
              data-testid="private-registry-save"
            >
              Save registry
            </Button>
            {deployment.privateRegistry ? (
              <DangerButton
                title="Clear the private registry?"
                description="The next build no longer looks there for packages, and can fail without them. The credential in the vault stays."
                disabled={!canManage || pending}
                onConfirm={() => handleSavePrivateRegistry(true)}
                testId="private-registry-clear"
              >
                Clear
              </DangerButton>
            ) : null}
          </Box>
        </Box>

        {runsCommands ? (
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
              Run one-off command
            </Typography>
            <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap", alignItems: "center" }}>
              <TextField
                size="small"
                label="Command"
                placeholder="node -v"
                value={execCmd}
                onChange={(e) => setExecCmd(e.target.value)}
                disabled={!canManage || pending}
                inputProps={{
                  "data-testid": "exec-cmd-input",
                  style: { fontFamily: MONO_FONT },
                }}
                sx={{ flexGrow: 1, minWidth: 220 }}
              />
              <TextField
                size="small"
                type="number"
                label="Replica (optional)"
                value={execReplica}
                onChange={(e) => setExecReplica(e.target.value)}
                disabled={!canManage || pending}
                inputProps={{ min: 0 }}
                sx={{ width: 150 }}
              />
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                disabled={!canManage || pending}
                onClick={handleRunCommand}
                data-testid="exec-run-btn"
              >
                {pending ? "Running…" : "Run command"}
              </Button>
            </Box>
            {execOutput ? (
              <Box
                component="pre"
                data-testid="exec-output"
                sx={{
                  m: 0,
                  p: 1.25,
                  borderRadius: 1,
                  border: "1px solid",
                  borderColor: "divider",
                  bgcolor: "background.default",
                  fontFamily: MONO_FONT,
                  fontSize: 12,
                  overflowX: "auto",
                  whiteSpace: "pre-wrap",
                }}
              >
                {execOutput}
              </Box>
            ) : null}
          </Box>
        ) : null}
      </Box>
      <FeedbackBanners error={error} notice={notice} testIdPrefix="build-exec" />
    </SettingsCard>
  );
}

BuildAndExecCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onUpdated: PropTypes.func,
};

function ScalingEventsCard({ deployment }) {
  const api = useDeploymentsApi();
  const [events, setEvents] = useState(null);
  const [error, setError] = useState("");
  const [tries, readAgain] = useReducer((n) => n + 1, 0);
  const [unavailable, setUnavailable] = useState(false);

  useEffect(() => {
    let cancelled = false;
    if (typeof api?.listScalingEvents !== "function") return undefined;
    setError("");
    api
      .listScalingEvents(deployment.id)
      .then((rows) => {
        if (!cancelled) setEvents(Array.isArray(rows) ? rows : []);
      })
      .catch((err) => {
        if (cancelled) return;
        if (isFeatureUnavailable(err)) setUnavailable(true);
        else setError(errorText(err, "Failed to load autoscaling decisions."));
      });
    return () => {
      cancelled = true;
    };
  }, [api, deployment.id, tries]);

  return (
    <SettingsCard
      title="Recent autoscaling decisions"
      description="Up to 50 most recent replica scale-up, scale-down, and cold-start decisions."
      testId="settings-scaling-events"
    >
      {unavailable ? (
        <Typography typography="s2" color="text.secondary">
          Autoscaling history is unavailable while autoscaling is disabled.
        </Typography>
      ) : !events ? (
        <Unread error={error} />
      ) : events.length === 0 ? (
        <Typography typography="s2" color="text.secondary">
          No autoscaling events recorded yet.
        </Typography>
      ) : (
        <Box sx={{ overflowX: "auto" }}>
          <Table size="small">
            <TableHead>
              <TableRow>
                <TableCell>Time</TableCell>
                <TableCell>Action</TableCell>
                <TableCell>Trigger</TableCell>
                <TableCell>Target</TableCell>
                <TableCell>Outcome</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {events.map((ev, idx) => (
                <TableRow key={`${ev.at}-${idx}`}>
                  <TableCell sx={{ fontFamily: MONO_FONT, fontSize: 12 }}>
                    {ev.at}
                  </TableCell>
                  <TableCell>{ev.kind}</TableCell>
                  <TableCell>{ev.reason?.trigger || "—"}</TableCell>
                  <TableCell>
                    {ev.reason
                      ? `${ev.reason.target} (${ev.reason.min}–${ev.reason.max})`
                      : "—"}
                  </TableCell>
                  <TableCell>{ev.outcome}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </Box>
      )}
      <FeedbackBanners
        error={error}
        onRefresh={readAgain}
        testIdPrefix="scaling-events"
      />
    </SettingsCard>
  );
}

ScalingEventsCard.propTypes = {
  deployment: PropTypes.object.isRequired,
};

export default function ResourcesSettingsSection({
  deployment,
  canManage,
  onUpdated,
}) {
  return (
    <Box
      data-testid="settings-section-resources"
      sx={{ display: "flex", flexDirection: "column", gap: 2 }}
    >
      {!canManage ? (
        <RoleReadOnlyNotice verb="change compute, storage, limits, or build settings" />
      ) : null}
      <ComputeSizeCard
        deployment={deployment}
        canManage={canManage}
        onUpdated={onUpdated}
      />
      <PersistentVolumesCard deployment={deployment} canManage={canManage} />
      <RunLimitsAndLogRetentionCard
        deployment={deployment}
        canManage={canManage}
        onUpdated={onUpdated}
      />
      <ModelSpendLimitCard deployment={deployment} canManage={canManage} />
      <BuildAndExecCard
        deployment={deployment}
        canManage={canManage}
        onUpdated={onUpdated}
      />
      <ScalingEventsCard deployment={deployment} />
    </Box>
  );
}

ResourcesSettingsSection.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onUpdated: PropTypes.func,
};
