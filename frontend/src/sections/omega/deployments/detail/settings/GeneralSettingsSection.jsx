import React, { useEffect, useId, useReducer, useRef, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import FormControl from "@mui/material/FormControl";
import FormControlLabel from "@mui/material/FormControlLabel";
import FormLabel from "@mui/material/FormLabel";
import MenuItem from "@mui/material/MenuItem";
import Radio from "@mui/material/Radio";
import RadioGroup from "@mui/material/RadioGroup";
import Switch from "@mui/material/Switch";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import { useDeploymentsApi } from "../../api/DeploymentsApiContext";
import { newIdempotencyKey } from "../../api/idempotency";
import {
  HOLD_LABELS,
  isClosing,
  servingRevision,
} from "../../lib/deploymentStatus";
import { liveRevisionOf } from "../../lib/format";
import {
  deleteFailureOf,
  holdOf,
  runsWhileStopped,
} from "../../lib/holdState";
import { NO_STUDIO_PAGE, opensStudioPage } from "../../lib/reach";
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
  metadataVersionOf,
} from "./SettingsPrimitives";
import {
  githubSourceBody,
  githubSourceProblem,
  isAppSource,
} from "../../lib/githubSource";
import GithubAppPicker from "./GithubAppPicker";
import GithubPushNotice from "./GithubPushNotice";

function MetadataCard({ deployment, canManage, onUpdated }) {
  const api = useDeploymentsApi();
  const [displayName, setDisplayName] = useState(deployment.displayName ?? "");
  const [description, setDescription] = useState(deployment.description ?? "");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    setDisplayName(deployment.displayName ?? "");
    setDescription(deployment.description ?? "");
  }, [deployment.displayName, deployment.description, deployment.id]);

  const handleSave = async () => {
    if (typeof api?.updateMetadata !== "function") return;
    setSaving(true);
    setError("");
    setNotice("");
    try {
      const updated = await api.updateMetadata(
        deployment.id,
        {
          expectedVersion: metadataVersionOf(deployment),
          displayName: displayName.trim() ? displayName.trim() : null,
          description: description.trim(),
        },
        { idempotencyKey: newIdempotencyKey("meta") },
      );
      setNotice("Deployment details saved.");
      onUpdated?.(updated);
    } catch (err) {
      setError(errorText(err, "Failed to update deployment details."));
    } finally {
      setSaving(false);
    }
  };

  return (
    <SettingsCard
      title="Deployment details"
      description="Display name and description shown across workspace lists and audit records."
      testId="settings-general-details"
    >
      <TextField
        size="small"
        label="Display name"
        placeholder={deployment.name}
        value={displayName}
        onChange={(e) => setDisplayName(e.target.value)}
        disabled={!canManage || saving}
        inputProps={{ maxLength: 80, "data-testid": "general-display-name" }}
      />
      <TextField
        size="small"
        label="Description"
        multiline
        minRows={2}
        value={description}
        onChange={(e) => setDescription(e.target.value)}
        disabled={!canManage || saving}
        inputProps={{ maxLength: 500, "data-testid": "general-description" }}
      />
      <FeedbackBanners
        error={error}
        notice={notice}
        onRefresh={() => onUpdated?.()}
        testIdPrefix="general-details"
      />
      <Box>
        <Button
          size="small"
          variant="contained"
          disabled={!canManage || saving}
          onClick={handleSave}
          data-testid="general-details-save"
        >
          {saving ? "Saving…" : "Save details"}
        </Button>
      </Box>
    </SettingsCard>
  );
}

MetadataCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onUpdated: PropTypes.func,
};

function TagsCard({ deployment, canManage, onUpdated }) {
  const api = useDeploymentsApi();
  const [tags, setTags] = useState(() => ({ ...(deployment.tags || {}) }));
  const [newKey, setNewKey] = useState("");
  const [newVal, setNewVal] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    setTags({ ...(deployment.tags || {}) });
  }, [deployment.id, deployment.tags]);

  const handleAdd = () => {
    const k = newKey.trim();
    const v = newVal.trim();
    if (!k) {
      setError("Tag key is required.");
      return;
    }
    setError("");
    setTags((prev) => ({ ...prev, [k]: v }));
    setNewKey("");
    setNewVal("");
  };

  const handleRemove = (k) => {
    setTags((prev) => {
      const next = { ...prev };
      delete next[k];
      return next;
    });
  };

  const handleSave = async () => {
    if (typeof api?.updateTags !== "function") return;
    setSaving(true);
    setError("");
    setNotice("");
    try {
      const updated = await api.updateTags(
        deployment.id,
        {
          expectedVersion: metadataVersionOf(deployment),
          tags,
        },
        { idempotencyKey: newIdempotencyKey("tags") },
      );
      setNotice("Tags saved.");
      onUpdated?.(updated);
    } catch (err) {
      setError(errorText(err, "Failed to update tags."));
    } finally {
      setSaving(false);
    }
  };

  const entries = Object.entries(tags);

  return (
    <SettingsCard
      title="Tags"
      description="Key-value labels for filtering deployments. Never store secrets in tags."
      testId="settings-general-tags"
    >
      <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap" }}>
        {entries.length === 0 ? (
          <Typography typography="s2" color="text.secondary">
            No tags configured.
          </Typography>
        ) : (
          entries.map(([k, v]) => (
            <Chip
              key={k}
              size="small"
              variant="outlined"
              label={v ? `${k}=${v}` : k}
              onDelete={canManage ? () => handleRemove(k) : undefined}
              data-testid={`deployment-tag-${k}`}
            />
          ))
        )}
      </Box>
      {canManage ? (
        <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap", alignItems: "center" }}>
          <TextField
            size="small"
            label="Key"
            placeholder="env"
            value={newKey}
            onChange={(e) => setNewKey(e.target.value)}
            inputProps={{ "data-testid": "tag-key-input" }}
          />
          <TextField
            size="small"
            label="Value"
            placeholder="production"
            value={newVal}
            onChange={(e) => setNewVal(e.target.value)}
            inputProps={{ "data-testid": "tag-value-input" }}
          />
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            onClick={handleAdd}
            data-testid="tag-add-btn"
          >
            Add tag
          </Button>
          <Button
            size="small"
            variant="contained"
            disabled={saving}
            onClick={handleSave}
            data-testid="tags-save-btn"
          >
            {saving ? "Saving…" : "Save tags"}
          </Button>
        </Box>
      ) : null}
      <FeedbackBanners
        error={error}
        notice={notice}
        onRefresh={() => onUpdated?.()}
        testIdPrefix="general-tags"
      />
    </SettingsCard>
  );
}

TagsCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onUpdated: PropTypes.func,
};

function ServingCard({ deployment, canManage, onUpdated }) {
  const api = useDeploymentsApi();
  const live = liveRevisionOf(deployment);
  const [studio, setStudio] = useState(live?.studio !== false);
  const [savingStudio, setSavingStudio] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    setStudio(live?.studio !== false);
  }, [live?.revision, live?.studio]);

  // While it is held the server keeps the number and refuses a new revision.
  const hold = holdOf(deployment)?.kind;
  const runs = servingRevision(deployment);
  // After a delete that failed nobody knows whether it is still there.
  const isKept =
    hold && hold !== "deleting" && !deleteFailureOf(deployment) && !runs;
  const kept = isKept ? deployment.liveRevision : null;
  // A stop holds the calls; the agent itself may run on.
  const keptWords = runsWhileStopped(deployment) ? "keeps running" : "is kept";
  const holdLabel = HOLD_LABELS[isClosing(deployment) ? "closing" : hold];
  // A new revision needs what a restart needs, so the reason is the same.
  const studioOff = manageAction(deployment, "restart").reason;
  const opens = opensStudioPage(deployment);
  const showsReason = Boolean(
    live && canManage && studioOff && (opens || studio),
  );
  const reasonId = useId();

  const handleSaveStudio = async (nextStudio) => {
    if (!live || typeof api?.updateRevisionEnv !== "function") return;
    setSavingStudio(true);
    setError("");
    setNotice("");
    try {
      const updated = await api.updateRevisionEnv(
        deployment.id,
        live.revision,
        {
          expectedRevision: live.revision,
          serve: { studio: nextStudio },
        },
        { idempotencyKey: newIdempotencyKey("studio") },
      );
      setStudio(nextStudio);
      setNotice(
        `New revision started with Studio ${nextStudio ? "enabled" : "disabled"}.`,
      );
      onUpdated?.(updated);
    } catch (err) {
      setError(errorText(err, "Failed to update Studio setting."));
    } finally {
      setSavingStudio(false);
    }
  };

  return (
    <SettingsCard
      title="Serving"
      description={
        opens
          ? "What runs now, and whether people can open Studio at its address."
          : "What runs now."
      }
      testId="settings-general-serving"
    >
      <Box sx={{ display: "flex", flexWrap: "wrap", gap: 2 }}>
        <Typography typography="s2" color="text.secondary">
          Live revision:{" "}
          <Box component="span" sx={{ fontFamily: MONO_FONT, color: "text.primary" }}>
            {runs ?? "None"}
          </Box>
          {hold ? ` (${holdLabel}${kept ? `, revision ${kept} ${keptWords}` : ""})` : ""}
        </Typography>
        {deployment.region ? (
          <Typography typography="s2" color="text.secondary">
            Region:{" "}
            <Box component="span" sx={{ fontFamily: MONO_FONT, color: "text.primary" }}>
              {deployment.region}
            </Box>
          </Typography>
        ) : null}
        {deployment.size ? (
          <Typography typography="s2" color="text.secondary">
            Size:{" "}
            <Box component="span" sx={{ fontFamily: MONO_FONT, color: "text.primary" }}>
              {deployment.size}
            </Box>
          </Typography>
        ) : null}
      </Box>

      {live && (opens || studio) ? (
        <FormControlLabel
          control={
            <Switch
              checked={studio}
              disabled={!canManage || Boolean(studioOff) || savingStudio}
              onChange={(e) => handleSaveStudio(e.target.checked)}
              inputProps={{
                "data-testid": "general-studio-toggle",
                "aria-describedby": showsReason ? reasonId : undefined,
              }}
            />
          }
          label="Expose Studio UI on this deployment (deploys a new revision)"
        />
      ) : null}
      {live && !opens && studio ? (
        <Typography typography="s2" color="text.secondary">
          {NO_STUDIO_PAGE}
        </Typography>
      ) : null}
      {showsReason ? (
        <Typography id={reasonId} typography="s2" color="text.secondary">
          {studioOff}
        </Typography>
      ) : null}

      <FeedbackBanners
        error={error}
        notice={notice}
        onRefresh={() => onUpdated?.()}
        testIdPrefix="general-serving"
      />
    </SettingsCard>
  );
}

ServingCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onUpdated: PropTypes.func,
};

/** What a part of the card needs that is not connected, and the way there. */
function NeedsGithubApp({ what, source, canManage, onGo, testId }) {
  if (isAppSource(source)) return null;
  return (
    <Box
      data-testid={testId}
      sx={{ display: "flex", gap: 1, flexWrap: "wrap", alignItems: "center" }}
    >
      <Typography
        typography="s2"
        color="text.secondary"
        sx={{ flex: "1 1 260px", minWidth: 0 }}
      >
        {what} a repository that is connected through the GitHub App.{" "}
        {source?.connected
          ? "This one is connected as a public repository."
          : "None is connected."}
        {canManage
          ? ""
          : " Ask an owner or admin of the organization to connect one."}
      </Typography>
      {canManage ? (
        <Button size="small" variant="outlined" color="inherit" onClick={onGo}>
          {source?.connected
            ? "Go to the connected repository"
            : "Connect through the GitHub App"}
        </Button>
      ) : null}
    </Box>
  );
}

NeedsGithubApp.propTypes = {
  what: PropTypes.string.isRequired,
  source: PropTypes.object,
  canManage: PropTypes.bool.isRequired,
  onGo: PropTypes.func.isRequired,
  testId: PropTypes.string,
};

function GithubAndPreviewsCard({ deployment, canManage, onUpdated }) {
  const api = useDeploymentsApi();
  const [source, setSource] = useState(null);
  const [previewsSetting, setPreviewsSetting] = useState(null);
  const [previewsList, setPreviewsList] = useState([]);
  const [unavailable, setUnavailable] = useState(false);
  const [isRead, setIsRead] = useState(false);
  const [tries, readAgain] = useReducer((n) => n + 1, 0);
  const [repo, setRepo] = useState("");
  const [branch, setBranch] = useState("main");
  const [rootPath, setRootPath] = useState("");
  const [way, setWay] = useState("public-webhook");
  // The repository chosen from the list of the GitHub App.
  const [picked, setPicked] = useState(null);
  const wayLabelId = useId();
  const appChoice = useRef(null);
  const connectedLine = useRef(null);
  const byApp = source?.connected ? isAppSource(source) : way === "app";
  // What GitHub's settings ask for: shown once, after connecting or a new secret.
  const [webhook, setWebhook] = useState(null);
  const [waitForCiEnabled, setWaitForCiEnabled] = useState(
    Boolean(deployment.waitForCi?.enabled),
  );
  const [waitForCiMinutes, setWaitForCiMinutes] = useState(
    String(deployment.waitForCi?.timeoutMinutes ?? 60),
  );
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  // The part of the card that asked last: its answer stands under its button.
  const [part, setPart] = useState("source");
  const begin = (name) => {
    setPart(name);
    setError("");
    setNotice("");
  };

  useEffect(() => {
    setWaitForCiEnabled(Boolean(deployment.waitForCi?.enabled));
    setWaitForCiMinutes(String(deployment.waitForCi?.timeoutMinutes ?? 60));
  }, [deployment.id, deployment.waitForCi]);

  useEffect(() => {
    let cancelled = false;
    if (typeof api?.getGithubSource !== "function") return undefined;
    setError("");
    Promise.all([
      api.getGithubSource(deployment.id).catch((err) => {
        if (isFeatureUnavailable(err)) {
          return { __unavailable: true };
        }
        throw err;
      }),
      typeof api.getPreviewSettings === "function"
        ? api.getPreviewSettings(deployment.id).catch(() => null)
        : Promise.resolve(null),
      typeof api.listPreviews === "function"
        ? api.listPreviews(deployment.id).catch(() => [])
        : Promise.resolve([]),
    ])
      .then(([src, prevSetting, prevRows]) => {
        if (cancelled) return;
        if (src?.__unavailable) {
          setUnavailable(true);
          return;
        }
        setSource(src);
        if (src?.repo) setRepo(src.repo);
        if (src?.branch) setBranch(src.branch);
        if (src?.path) setRootPath(src.path);
        if (prevSetting) setPreviewsSetting(prevSetting);
        setPreviewsList(Array.isArray(prevRows) ? prevRows : []);
        setIsRead(true);
      })
      .catch((err) => {
        if (!cancelled) setError(errorText(err, "Could not load GitHub source."));
      });
    return () => {
      cancelled = true;
    };
  }, [api, deployment.id, tries]);

  const chooseWay = (next) => {
    setWay(next);
    setPicked(null);
    begin("source");
  };
  const pick = (next) => {
    setPicked(next);
    if (next?.defaultBranch) setBranch(next.defaultBranch);
  };
  /** From a part that needs the GitHub App to where one is connected. */
  const goToSource = () => {
    if (source?.connected) {
      connectedLine.current?.focus();
      return;
    }
    if (way !== "app") chooseWay("app");
    appChoice.current?.focus();
  };

  // Connecting through the App turns previews on, disconnecting takes them down.
  const readPreviews = async () => {
    const [setting, rows] = await Promise.all([
      api.getPreviewSettings?.(deployment.id).catch(() => null),
      api.listPreviews?.(deployment.id).catch(() => null),
    ]);
    if (setting) setPreviewsSetting(setting);
    if (Array.isArray(rows)) setPreviewsList(rows);
  };

  const handleConnect = async () => {
    if (typeof api?.connectGithubSource !== "function") return;
    begin("source");
    if (byApp && !source?.connected && (!picked || !branch.trim())) {
      setError("Choose an account and a repository, and name the branch.");
      return;
    }
    // A connected one of the App has its repository; only the branch is typed.
    if (!branch.trim() || (!byApp && !repo.trim())) {
      setError("Repository (owner/name) and branch are required.");
      return;
    }
    setSaving(true);
    try {
      const res = await api.connectGithubSource(
        deployment.id,
        githubSourceBody(source, { repo, branch, path: rootPath, picked }),
        { idempotencyKey: newIdempotencyKey("gh") },
      );
      const connected = res?.source || res;
      setSource(connected);
      setPicked(null);
      if (connected?.repo) setRepo(connected.repo);
      if (res?.webhook?.secret) setWebhook(res.webhook);
      setNotice("GitHub source connected.");
      onUpdated?.();
      await readPreviews();
    } catch (err) {
      setError(githubSourceProblem(err, source));
    } finally {
      setSaving(false);
    }
  };

  const handleDisconnect = async () => {
    if (typeof api?.disconnectGithubSource !== "function") return;
    begin("source");
    setSaving(true);
    try {
      await api.disconnectGithubSource(deployment.id);
      setSource({ connected: false });
      setWay(byApp ? "app" : "public-webhook");
      if (byApp) setRepo("");
      setWebhook(null);
      setNotice("GitHub source disconnected.");
      onUpdated?.();
      await readPreviews();
    } catch (err) {
      setError(errorText(err, "Failed to disconnect GitHub source."));
    } finally {
      setSaving(false);
    }
  };

  const handleRotateWebhook = async () => {
    if (typeof api?.rotateGithubWebhookSecret !== "function") return;
    begin("source");
    setSaving(true);
    try {
      const res = await api.rotateGithubWebhookSecret(deployment.id);
      if (res?.secret || res?.webhook?.secret) {
        setWebhook(res.webhook ?? { secret: res.secret });
      }
      setNotice("GitHub webhook secret rotated.");
    } catch (err) {
      setError(errorText(err, "Failed to rotate webhook secret."));
    } finally {
      setSaving(false);
    }
  };

  const handleSaveWaitForCi = async () => {
    if (typeof api?.updateWaitForCi !== "function") return;
    begin("ci");
    const mins = Number(waitForCiMinutes);
    if (
      waitForCiEnabled &&
      (!Number.isSafeInteger(mins) || mins < 5 || mins > 240)
    ) {
      setError("Wait-for-CI timeout must be an integer between 5 and 240 minutes.");
      return;
    }
    setSaving(true);
    try {
      const updated = await api.updateWaitForCi(
        deployment.id,
        {
          expectedVersion: metadataVersionOf(deployment),
          waitForCi: waitForCiEnabled
            ? { enabled: true, timeoutMinutes: mins }
            : null,
        },
        { idempotencyKey: newIdempotencyKey("waitci") },
      );
      setNotice("Wait-for-CI setting saved.");
      onUpdated?.(updated);
    } catch (err) {
      setError(errorText(err, "Failed to save wait-for-CI setting."));
    } finally {
      setSaving(false);
    }
  };

  const handleSavePreviews = async () => {
    if (!previewsSetting || typeof api?.updatePreviewSettings !== "function") {
      return;
    }
    begin("previews");
    setSaving(true);
    try {
      const updated = await api.updatePreviewSettings(deployment.id, {
        enabled: Boolean(previewsSetting.enabled),
        secrets: previewsSetting.secrets === "inherit" ? "inherit" : "none",
        maxOpen: Number(previewsSetting.maxOpen) || 3,
      });
      setPreviewsSetting(updated);
      setNotice("Pull-request preview settings saved.");
    } catch (err) {
      setError(errorText(err, "Failed to save preview settings."));
    } finally {
      setSaving(false);
    }
  };

  const answerOf = (name) =>
    part === name ? (
      <FeedbackBanners
        error={error}
        notice={notice}
        testIdPrefix="general-github"
      />
    ) : null;

  return (
    <SettingsCard
      title="GitHub source, CI gate & pull-request previews"
      description="Connect a GitHub repository for auto-deploy on push, require passing checks before deploying, and configure PR previews."
      testId="settings-general-github"
    >
      {unavailable ? (
        <Typography typography="s2" color="text.secondary">
          GitHub auto-deploy is not configured for this workspace.
        </Typography>
      ) : !isRead ? (
        <Unread error={error} />
      ) : (
        <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
          {source?.connected ? (
            <Typography
              ref={connectedLine}
              tabIndex={-1}
              typography="s2"
              color="text.secondary"
              data-testid="github-connected-as"
            >
              {byApp
                ? "Connected through the GitHub App."
                : "Connected as a public repository."}{" "}
              To connect it the other way, disconnect it first.
            </Typography>
          ) : (
            <FormControl disabled={!canManage || saving}>
              <FormLabel id={wayLabelId} sx={{ typography: "s2" }}>
                How the repository is connected
              </FormLabel>
              <RadioGroup
                row
                aria-labelledby={wayLabelId}
                value={way}
                onChange={(e) => chooseWay(e.target.value)}
              >
                <FormControlLabel
                  value="public-webhook"
                  control={<Radio size="small" />}
                  label="Public repository"
                />
                <FormControlLabel
                  value="app"
                  control={<Radio size="small" inputRef={appChoice} />}
                  label="GitHub App (also private ones)"
                />
              </RadioGroup>
            </FormControl>
          )}
          {byApp && !source?.connected && canManage ? (
            <GithubAppPicker
              picked={picked}
              onPick={pick}
              disabled={saving}
            />
          ) : null}
          <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap" }}>
            {byApp && !source?.connected ? null : (
              <TextField
                size="small"
                label="Repository (owner/repo)"
                value={repo}
                onChange={(e) => setRepo(e.target.value)}
                disabled={!canManage || saving || byApp}
                inputProps={{ "data-testid": "github-repo-input" }}
              />
            )}
            <TextField
              size="small"
              label="Branch"
              value={branch}
              onChange={(e) => setBranch(e.target.value)}
              disabled={!canManage || saving}
              inputProps={{ "data-testid": "github-branch-input" }}
            />
            <TextField
              size="small"
              label="Subdirectory (optional)"
              value={rootPath}
              onChange={(e) => setRootPath(e.target.value)}
              disabled={!canManage || saving}
            />
          </Box>
          <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap" }}>
            <Button
              size="small"
              variant="contained"
              disabled={!canManage || saving}
              onClick={handleConnect}
              data-testid="github-connect-btn"
            >
              {source?.connected ? "Update GitHub source" : "Connect GitHub source"}
            </Button>
            {source?.connected ? (
              <>
                {/* The GitHub App has no such secret. */}
                {source.mode === "public-webhook" ? (
                  <DangerButton
                    title={`Make a new webhook secret for ${source.repo || "this repository"}?`}
                    description="The current secret stops at once. A push deploys nothing until you enter the new one in the webhook settings on GitHub."
                    color="inherit"
                    disabled={!canManage || saving}
                    onConfirm={handleRotateWebhook}
                    testId="github-webhook-secret-rotate"
                  >
                    Rotate webhook secret
                  </DangerButton>
                ) : null}
                <DangerButton
                  title={`Disconnect ${source.repo || "this repository"}?`}
                  description="A push no longer deploys, and the open previews are taken down. What runs now stays."
                  disabled={!canManage || saving}
                  onConfirm={handleDisconnect}
                  testId="github-disconnect-btn"
                >
                  Disconnect
                </DangerButton>
              </>
            ) : null}
          </Box>
          {answerOf("source")}
          <GithubPushNotice
            deployment={deployment}
            source={source}
            canManage={canManage}
            onSource={setSource}
            onLive={onUpdated}
          />
          {webhook?.secret ? (
            <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
              {webhook.url ? (
                <>
                  <Typography typography="s2" color="text.secondary">
                    One step is left, on GitHub: open the repository, Settings,
                    Webhooks, Add webhook. Enter this address and this secret,
                    choose the content type application/json
                    {webhook.events?.includes("pull_request")
                      ? " and the events Pushes and Pull requests."
                      : " and the event Just the push event."}{" "}
                    Until then a push deploys nothing.
                  </Typography>
                  <CopyableValue
                    label="Webhook address"
                    value={webhook.url}
                    testId="github-webhook-url"
                    secret
                  />
                </>
              ) : null}
              <CopyableValue
                label="Webhook secret (shown once)"
                value={webhook.secret}
                testId="github-webhook-secret-reveal"
                secret
              />
            </Box>
          ) : null}

          <Box
            sx={{
              pt: 1.5,
              borderTop: "1px solid",
              borderColor: "divider",
              display: "flex",
              gap: 1.5,
              flexWrap: "wrap",
              alignItems: "center",
            }}
          >
            <FormControlLabel
              control={
                <Switch
                  checked={waitForCiEnabled}
                  disabled={!canManage || saving}
                  onChange={(e) => setWaitForCiEnabled(e.target.checked)}
                  inputProps={{ "data-testid": "wait-for-ci-toggle" }}
                />
              }
              label="Wait for GitHub CI checks before deploying"
            />
            {waitForCiEnabled ? (
              <TextField
                size="small"
                type="number"
                label="Timeout (minutes, 5–240)"
                value={waitForCiMinutes}
                onChange={(e) => setWaitForCiMinutes(e.target.value)}
                disabled={!canManage || saving}
                inputProps={{ min: 5, max: 240, "data-testid": "wait-for-ci-timeout" }}
              />
            ) : null}
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled={!canManage || saving}
              onClick={handleSaveWaitForCi}
              data-testid="wait-for-ci-save"
            >
              Save CI gate
            </Button>
          </Box>
          {answerOf("ci")}
          <NeedsGithubApp
            what="Waiting for CI needs"
            source={source}
            canManage={canManage}
            onGo={goToSource}
            testId="wait-for-ci-needs-app"
          />

          {previewsSetting ? (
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
                Pull-request previews
              </Typography>
              <Box sx={{ display: "flex", gap: 1.5, flexWrap: "wrap", alignItems: "center" }}>
                <FormControlLabel
                  control={
                    <Switch
                      checked={Boolean(previewsSetting.enabled)}
                      disabled={!canManage || saving}
                      onChange={(e) =>
                        setPreviewsSetting((prev) => ({
                          ...prev,
                          enabled: e.target.checked,
                        }))
                      }
                      inputProps={{ "data-testid": "previews-enabled-toggle" }}
                    />
                  }
                  label="Enable PR previews"
                />
                <TextField
                  select
                  size="small"
                  label="Preview secrets"
                  value={previewsSetting.secrets || "none"}
                  onChange={(e) =>
                    setPreviewsSetting((prev) => ({
                      ...prev,
                      secrets: e.target.value,
                    }))
                  }
                  disabled={!canManage || saving}
                  inputProps={{ "data-testid": "previews-secrets-select" }}
                >
                  <MenuItem value="none">None (isolated)</MenuItem>
                  <MenuItem value="inherit">Inherit deployment secrets</MenuItem>
                </TextField>
                <TextField
                  size="small"
                  type="number"
                  label="Max open (1–10)"
                  value={previewsSetting.maxOpen ?? 3}
                  onChange={(e) =>
                    setPreviewsSetting((prev) => ({
                      ...prev,
                      maxOpen: Number(e.target.value),
                    }))
                  }
                  disabled={!canManage || saving}
                  inputProps={{ min: 1, max: 10 }}
                />
                <Button
                  size="small"
                  variant="outlined"
                  color="inherit"
                  disabled={!canManage || saving}
                  onClick={handleSavePreviews}
                  data-testid="previews-save-btn"
                >
                  Save previews
                </Button>
              </Box>
              {answerOf("previews")}
              <NeedsGithubApp
                what="Previews of pull requests need"
                source={source}
                canManage={canManage}
                onGo={goToSource}
                testId="previews-need-app"
              />
              {previewsList.length > 0 ? (
                <Typography typography="s3" color="text.secondary">
                  Active previews: {previewsList.length}
                </Typography>
              ) : null}
            </Box>
          ) : null}
        </Box>
      )}
      {isRead ? null : (
        <FeedbackBanners
          error={error}
          onRefresh={readAgain}
          testIdPrefix="general-github"
        />
      )}
    </SettingsCard>
  );
}

GithubAndPreviewsCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onUpdated: PropTypes.func,
};

export default function GeneralSettingsSection({
  deployment,
  canManage,
  onUpdated,
}) {
  return (
    <Box
      data-testid="settings-section-general"
      sx={{ display: "flex", flexDirection: "column", gap: 2 }}
    >
      {!canManage ? <RoleReadOnlyNotice verb="change general deployment settings" /> : null}
      <MetadataCard
        deployment={deployment}
        canManage={canManage}
        onUpdated={onUpdated}
      />
      <TagsCard
        deployment={deployment}
        canManage={canManage}
        onUpdated={onUpdated}
      />
      <ServingCard
        deployment={deployment}
        canManage={canManage}
        onUpdated={onUpdated}
      />
      <GithubAndPreviewsCard
        deployment={deployment}
        canManage={canManage}
        onUpdated={onUpdated}
      />
    </Box>
  );
}

GeneralSettingsSection.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onUpdated: PropTypes.func,
};
