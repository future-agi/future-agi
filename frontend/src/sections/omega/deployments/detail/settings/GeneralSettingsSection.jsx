import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import FormControlLabel from "@mui/material/FormControlLabel";
import MenuItem from "@mui/material/MenuItem";
import Switch from "@mui/material/Switch";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { useNavigate } from "react-router-dom";

import { useDeploymentsApi } from "../../api/DeploymentsApiContext";
import { newIdempotencyKey } from "../../api/idempotency";
import { forgetAccessToken } from "../../lib/accessTokens";
import { isBusy, liveRevisionOf } from "../../lib/format";
import { deploymentsPath } from "../../lib/links";
import {
  ConfirmDangerDialog,
  CopyableValue,
  DangerButton,
  FeedbackBanners,
  MONO_FONT,
  RoleReadOnlyNotice,
  SettingsCard,
  errorText,
  isFeatureUnavailable,
  metadataVersionOf,
} from "./SettingsPrimitives";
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

function ServingAndLifecycleCard({ deployment, canManage, onUpdated }) {
  const api = useDeploymentsApi();
  const live = liveRevisionOf(deployment);
  const [studio, setStudio] = useState(live?.studio !== false);
  const [savingStudio, setSavingStudio] = useState(false);
  const [suspending, setSuspending] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    setStudio(live?.studio !== false);
  }, [live?.revision, live?.studio]);

  const busy = isBusy(deployment.status);
  const suspended = Boolean(deployment.suspended);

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

  const handleToggleSuspend = async () => {
    if (!deployment.liveRevision) return;
    const fn = suspended ? api?.unsuspend : api?.suspend;
    if (typeof fn !== "function") return;
    setSuspending(true);
    setError("");
    setNotice("");
    try {
      const updated = await fn(
        deployment.id,
        { expectedRevision: deployment.liveRevision },
        { idempotencyKey: newIdempotencyKey(suspended ? "unsuspend" : "suspend") },
      );
      setNotice(
        suspended
          ? "Deployment resumed from pause."
          : "Deployment paused (replicas stopped).",
      );
      onUpdated?.(updated);
    } catch (err) {
      setError(
        errorText(
          err,
          suspended
            ? "Failed to unsuspend deployment."
            : "Failed to suspend deployment.",
        ),
      );
    } finally {
      setSuspending(false);
    }
  };

  return (
    <SettingsCard
      title="Serving & pause control"
      description="Toggle Studio access on the served endpoint or temporarily pause serving without deleting revisions."
      testId="settings-general-serving"
    >
      <Box sx={{ display: "flex", flexWrap: "wrap", gap: 2 }}>
        <Typography typography="s2" color="text.secondary">
          Live revision:{" "}
          <Box component="span" sx={{ fontFamily: MONO_FONT, color: "text.primary" }}>
            {deployment.liveRevision ?? "None"}
          </Box>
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

      {live ? (
        <FormControlLabel
          control={
            <Switch
              checked={studio}
              disabled={!canManage || busy || savingStudio}
              onChange={(e) => handleSaveStudio(e.target.checked)}
              inputProps={{ "data-testid": "general-studio-toggle" }}
            />
          }
          label="Expose Studio UI on this deployment (deploys a new revision)"
        />
      ) : null}

      <Box sx={{ display: "flex", gap: 1, alignItems: "center", flexWrap: "wrap" }}>
        <Button
          size="small"
          variant="outlined"
          color={suspended ? "primary" : "warning"}
          disabled={!canManage || busy || !deployment.liveRevision || suspending}
          onClick={handleToggleSuspend}
          data-testid="general-suspend-toggle"
        >
          {suspending
            ? "Updating…"
            : suspended
              ? "Resume paused deployment"
              : "Pause (suspend) deployment"}
        </Button>
      </Box>

      <FeedbackBanners
        error={error}
        notice={notice}
        onRefresh={() => onUpdated?.()}
        testIdPrefix="general-serving"
      />
    </SettingsCard>
  );
}

ServingAndLifecycleCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onUpdated: PropTypes.func,
};

function GithubAndPreviewsCard({ deployment, canManage, onUpdated }) {
  const api = useDeploymentsApi();
  const [source, setSource] = useState(null);
  const [previewsSetting, setPreviewsSetting] = useState(null);
  const [previewsList, setPreviewsList] = useState([]);
  const [unavailable, setUnavailable] = useState(false);
  const [loading, setLoading] = useState(false);
  const [repo, setRepo] = useState("");
  const [branch, setBranch] = useState("main");
  const [rootPath, setRootPath] = useState("");
  const [webhookSecret, setWebhookSecret] = useState(null);
  const [waitForCiEnabled, setWaitForCiEnabled] = useState(
    Boolean(deployment.waitForCi?.enabled),
  );
  const [waitForCiMinutes, setWaitForCiMinutes] = useState(
    String(deployment.waitForCi?.timeoutMinutes ?? 60),
  );
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    setWaitForCiEnabled(Boolean(deployment.waitForCi?.enabled));
    setWaitForCiMinutes(String(deployment.waitForCi?.timeoutMinutes ?? 60));
  }, [deployment.id, deployment.waitForCi]);

  useEffect(() => {
    let cancelled = false;
    if (typeof api?.getGithubSource !== "function") return undefined;
    setLoading(true);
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
      })
      .catch((err) => {
        if (!cancelled) setError(errorText(err, "Could not load GitHub source."));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [api, deployment.id]);

  const handleConnect = async () => {
    if (typeof api?.connectGithubSource !== "function") return;
    if (!repo.trim() || !branch.trim()) {
      setError("Repository (owner/name) and branch are required.");
      return;
    }
    setSaving(true);
    setError("");
    setNotice("");
    try {
      const res = await api.connectGithubSource(
        deployment.id,
        {
          repo: repo.trim(),
          branch: branch.trim(),
          ...(rootPath.trim() ? { path: rootPath.trim() } : {}),
        },
        { idempotencyKey: newIdempotencyKey("gh") },
      );
      setSource(res?.source || res);
      if (res?.webhook?.secret) setWebhookSecret(res.webhook.secret);
      setNotice("GitHub source connected.");
      onUpdated?.();
    } catch (err) {
      setError(errorText(err, "Failed to connect GitHub source."));
    } finally {
      setSaving(false);
    }
  };

  const handleDisconnect = async () => {
    if (typeof api?.disconnectGithubSource !== "function") return;
    setSaving(true);
    setError("");
    setNotice("");
    try {
      await api.disconnectGithubSource(deployment.id);
      setSource({ connected: false });
      setWebhookSecret(null);
      setNotice("GitHub source disconnected.");
      onUpdated?.();
    } catch (err) {
      setError(errorText(err, "Failed to disconnect GitHub source."));
    } finally {
      setSaving(false);
    }
  };

  const handleRotateWebhook = async () => {
    if (typeof api?.rotateGithubWebhookSecret !== "function") return;
    setSaving(true);
    setError("");
    setNotice("");
    try {
      const res = await api.rotateGithubWebhookSecret(deployment.id);
      if (res?.secret || res?.webhook?.secret) {
        setWebhookSecret(res.secret || res.webhook.secret);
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
    const mins = Number(waitForCiMinutes);
    if (
      waitForCiEnabled &&
      (!Number.isSafeInteger(mins) || mins < 5 || mins > 240)
    ) {
      setError("Wait-for-CI timeout must be an integer between 5 and 240 minutes.");
      return;
    }
    setSaving(true);
    setError("");
    setNotice("");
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
    setSaving(true);
    setError("");
    setNotice("");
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
      ) : loading ? (
        <Typography typography="s2" color="text.secondary">
          Loading GitHub source…
        </Typography>
      ) : (
        <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5 }}>
          <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap" }}>
            <TextField
              size="small"
              label="Repository (owner/repo)"
              value={repo}
              onChange={(e) => setRepo(e.target.value)}
              disabled={!canManage || saving}
              inputProps={{ "data-testid": "github-repo-input" }}
            />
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
                  description={
                    // The server takes the previews down only for this kind.
                    source.mode === "public-webhook"
                      ? "A push no longer deploys, and the open previews are taken down. What runs now stays."
                      : "A push no longer deploys. What runs now stays."
                  }
                  disabled={!canManage || saving}
                  onConfirm={handleDisconnect}
                  testId="github-disconnect-btn"
                >
                  Disconnect
                </DangerButton>
              </>
            ) : null}
          </Box>
          <GithubPushNotice
            deployment={deployment}
            source={source}
            canManage={canManage}
            onSource={setSource}
            onLive={onUpdated}
          />
          {webhookSecret ? (
            <CopyableValue
              label="Webhook secret (shown once)"
              value={webhookSecret}
              testId="github-webhook-secret-reveal"
              secret
            />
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
              {previewsList.length > 0 ? (
                <Typography typography="s3" color="text.secondary">
                  Active previews: {previewsList.length}
                </Typography>
              ) : null}
            </Box>
          ) : null}
        </Box>
      )}
      <FeedbackBanners error={error} notice={notice} testIdPrefix="general-github" />
    </SettingsCard>
  );
}

GithubAndPreviewsCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onUpdated: PropTypes.func,
};

function DeleteDeploymentCard({ deployment, canManage }) {
  const api = useDeploymentsApi();
  const navigate = useNavigate();
  const [open, setOpen] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [error, setError] = useState("");

  const handleDelete = async () => {
    if (typeof api?.remove !== "function") return;
    setDeleting(true);
    setError("");
    try {
      await api.remove(deployment.id);
      forgetAccessToken(deployment.id);
      navigate(deploymentsPath());
    } catch (err) {
      setError(errorText(err, "Failed to delete deployment."));
      setDeleting(false);
    }
  };

  return (
    <SettingsCard
      title="Delete deployment"
      description="Permanently stops this deployment and deletes all revisions, containers, images, and run data."
      testId="settings-general-delete"
    >
      {!canManage ? (
        <Alert severity="info" variant="outlined">
          Only workspace owners and admins can delete a deployment.
        </Alert>
      ) : (
        <Box>
          <Button
            size="small"
            variant="outlined"
            color="error"
            onClick={() => setOpen(true)}
            data-testid="general-delete-open"
          >
            Delete deployment
          </Button>
        </Box>
      )}
      <ConfirmDangerDialog
        open={open}
        title={`Delete ${deployment.name}?`}
        description="This stops the serving endpoint and removes every revision and stored artifact. This action cannot be undone."
        confirmLabel="Delete permanently"
        requireText={deployment.name}
        pending={deleting}
        error={error}
        onClose={() => setOpen(false)}
        onConfirm={handleDelete}
        testId="general-delete-dialog"
      />
    </SettingsCard>
  );
}

DeleteDeploymentCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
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
      <ServingAndLifecycleCard
        deployment={deployment}
        canManage={canManage}
        onUpdated={onUpdated}
      />
      <GithubAndPreviewsCard
        deployment={deployment}
        canManage={canManage}
        onUpdated={onUpdated}
      />
      <DeleteDeploymentCard deployment={deployment} canManage={canManage} />
    </Box>
  );
}

GeneralSettingsSection.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onUpdated: PropTypes.func,
};
