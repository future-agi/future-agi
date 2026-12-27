import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Checkbox from "@mui/material/Checkbox";
import Chip from "@mui/material/Chip";
import FormControlLabel from "@mui/material/FormControlLabel";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import { replayBlockProps } from "src/utils/replay-block";

import { useDeploymentsApi } from "../../api/DeploymentsApiContext";
import { parseEnvLines } from "../../api/deploymentSettingsApi";
import { newIdempotencyKey } from "../../api/idempotency";
import { isBusy, liveRevisionOf } from "../../lib/format";
import {
  DangerButton,
  FeedbackBanners,
  MONO_FONT,
  RoleReadOnlyNotice,
  SettingsCard,
  Unread,
  errorText,
  isFeatureUnavailable,
} from "./SettingsPrimitives";

function formatThreadRetention(minutes) {
  if (minutes === null || minutes === undefined) {
    return "No thread retention override is set on this revision.";
  }
  if (minutes % 1440 === 0) {
    const days = minutes / 1440;
    return `Threads are kept for ${days} ${days === 1 ? "day" : "days"}, then removed.`;
  }
  if (minutes % 60 === 0) {
    const hours = minutes / 60;
    return `Threads are kept for ${hours} ${hours === 1 ? "hour" : "hours"}, then removed.`;
  }
  return `Threads are kept for ${minutes} ${minutes === 1 ? "minute" : "minutes"}, then removed.`;
}

/** What an agent loses with a group; a name it also has from elsewhere stays. */
function unlinkLoss(agent, names) {
  if (!names?.length)
    return `A new revision of ${agent} is deployed without this group. The group itself is kept.`;
  const shown = names.slice(0, 5).join(", ");
  const rest = names.length - 5;
  const list = rest > 0 ? `${shown} and ${rest} more` : shown;
  return `A new revision of ${agent} is deployed without what it has from this group: ${list}. The group itself is kept.`;
}

function LiveEnvEditorCard({ deployment, canManage, onUpdated }) {
  const api = useDeploymentsApi();
  const live = liveRevisionOf(deployment);
  const existingKeys = Object.keys(live?.env || deployment.env || {}).sort();
  const [setLines, setSetLines] = useState("");
  const [unsetKeys, setUnsetKeys] = useState([]);
  const [changeMessage, setChangeMessage] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const busy = isBusy(deployment.status);

  const toggleUnset = (key) => {
    setUnsetKeys((prev) =>
      prev.includes(key) ? prev.filter((k) => k !== key) : [...prev, key],
    );
  };

  const handleApply = async () => {
    if (!live || typeof api?.updateRevisionEnv !== "function") return;
    const parsedSet = setLines.trim() ? parseEnvLines(setLines) : {};
    if (parsedSet === null) {
      setError(
        "Write each variable as NAME=value on its own line (letters, digits, underscores).",
      );
      return;
    }
    const setEntries = Object.keys(parsedSet);
    if (setEntries.length === 0 && unsetKeys.length === 0) {
      setError("Add variables to set or select existing keys to remove.");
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
          ...(setEntries.length > 0 ? { set: parsedSet } : {}),
          ...(unsetKeys.length > 0 ? { unset: unsetKeys } : {}),
          ...(changeMessage.trim() ? { message: changeMessage.trim() } : {}),
        },
        { idempotencyKey: newIdempotencyKey("env-edit") },
      );
      setSetLines("");
      setUnsetKeys([]);
      setChangeMessage("");
      setNotice("Environment change accepted; a new revision is deploying.");
      onUpdated?.(updated);
    } catch (err) {
      setError(errorText(err, "Failed to update environment variables."));
    } finally {
      setSaving(false);
    }
  };

  return (
    <SettingsCard
      title="Edit environment variables"
      description="Add, update, or remove plain environment variables directly without re-uploading your project bundle."
      testId="settings-env-live-editor"
    >
      {!live ? (
        <Typography typography="s2" color="text.secondary">
          Deploy a live revision before editing environment variables inline.
        </Typography>
      ) : (
        <>
          <TextField
            {...replayBlockProps()}
            size="small"
            multiline
            minRows={3}
            label="Set variables (one NAME=value per line)"
            placeholder={"LOG_LEVEL=info\nFEATURE_FLAG=true"}
            value={setLines}
            onChange={(e) => setSetLines(e.target.value)}
            disabled={!canManage || busy || saving}
            inputProps={{
              "data-testid": "env-set-lines-input",
              style: { fontFamily: MONO_FONT },
            }}
          />
          {existingKeys.length > 0 ? (
            <Box sx={{ display: "flex", flexDirection: "column", gap: 0.5 }}>
              <Typography typography="s3" color="text.secondary">
                Select existing variables to remove:
              </Typography>
              <Box sx={{ display: "flex", gap: 0.75, flexWrap: "wrap" }}>
                {existingKeys.map((key) => {
                  const marked = unsetKeys.includes(key);
                  return (
                    <Chip
                      key={key}
                      size="small"
                      variant="outlined"
                      color={marked ? "error" : "default"}
                      label={marked ? `Remove ${key}` : key}
                      onClick={canManage ? () => toggleUnset(key) : undefined}
                      data-testid={`env-unset-chip-${key}`}
                    />
                  );
                })}
              </Box>
            </Box>
          ) : null}
          <TextField
            size="small"
            label="Change note (optional)"
            value={changeMessage}
            onChange={(e) => setChangeMessage(e.target.value)}
            disabled={!canManage || busy || saving}
            inputProps={{ maxLength: 500 }}
          />
          <Box>
            <Button
              size="small"
              variant="contained"
              disabled={!canManage || busy || saving}
              onClick={handleApply}
              data-testid="env-live-save-btn"
            >
              {saving ? "Deploying revision…" : "Apply environment change"}
            </Button>
          </Box>
        </>
      )}
      <FeedbackBanners
        error={error}
        notice={notice}
        onRefresh={() => onUpdated?.()}
        testIdPrefix="env-live-editor"
      />
    </SettingsCard>
  );
}

LiveEnvEditorCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onUpdated: PropTypes.func,
};

function SecretRefsEditorCard({ deployment, canManage, onUpdated }) {
  const api = useDeploymentsApi();
  const live = liveRevisionOf(deployment);
  const bound = Array.isArray(live?.secretRefs)
    ? live.secretRefs
    : Array.isArray(deployment.secretRefs)
      ? deployment.secretRefs
      : [];
  const boundKey = bound.join(",");
  const [vaultNames, setVaultNames] = useState([]);
  const [selected, setSelected] = useState(() => new Set(bound));
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    setSelected(new Set(boundKey ? boundKey.split(",") : []));
  }, [deployment.id, live?.revision, boundKey]);

  useEffect(() => {
    let cancelled = false;
    if (typeof api?.credentials !== "function") return undefined;
    api
      .credentials()
      .then((rows) => {
        if (!cancelled && Array.isArray(rows)) {
          setVaultNames(
            rows
              .filter((row) => row?.status !== "revoked" && row?.name)
              .map((row) => row.name)
              .sort(),
          );
        }
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [api, deployment.id]);

  const allNames = Array.from(new Set([...bound, ...vaultNames])).sort();
  const toggleName = (name) => {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(name)) next.delete(name);
      else next.add(name);
      return next;
    });
  };

  const handleSave = async () => {
    if (!live || typeof api?.updateRevisionEnv !== "function") return;
    const add = Array.from(selected).filter((n) => !bound.includes(n));
    const remove = bound.filter((n) => !selected.has(n));
    if (add.length === 0 && remove.length === 0) {
      setError("No secret reference changes selected.");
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
          secretRefs: {
            ...(add.length > 0 ? { add } : {}),
            ...(remove.length > 0 ? { remove } : {}),
          },
        },
        { idempotencyKey: newIdempotencyKey("secret-refs") },
      );
      setNotice("Secret references updated; a new revision is deploying.");
      onUpdated?.(updated);
    } catch (err) {
      setError(errorText(err, "Failed to update secret references."));
    } finally {
      setSaving(false);
    }
  };

  return (
    <SettingsCard
      title="Edit bound vault secrets"
      description="Attach or detach workspace vault credentials for this deployment. Secret values never leave the deployment service. An app that calls a model needs a model key of its own here, for example OPENAI_API_KEY."
      testId="settings-secret-refs-editor"
    >
      {!live ? (
        <Typography typography="s2" color="text.secondary">
          Deploy a live revision to manage secret references.
        </Typography>
      ) : allNames.length === 0 ? (
        <Typography typography="s2" color="text.secondary">
          This workspace has no secrets yet. Owners and admins add them under
          Secrets on the Deployments page.
        </Typography>
      ) : (
        <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
          <Box sx={{ display: "flex", flexWrap: "wrap", gap: 1 }}>
            {allNames.map((name) => (
              <FormControlLabel
                key={name}
                control={
                  <Checkbox
                    size="small"
                    checked={selected.has(name)}
                    disabled={!canManage || saving}
                    onChange={() => toggleName(name)}
                    inputProps={{ "data-testid": `secret-ref-checkbox-${name}` }}
                  />
                }
                label={
                  <Typography typography="s2" sx={{ fontFamily: MONO_FONT }}>
                    {name}
                  </Typography>
                }
              />
            ))}
          </Box>
          <Box>
            <Button
              size="small"
              variant="contained"
              disabled={!canManage || saving || isBusy(deployment.status)}
              onClick={handleSave}
              data-testid="secret-refs-save-btn"
            >
              {saving ? "Saving…" : "Save secret references"}
            </Button>
          </Box>
        </Box>
      )}
      <FeedbackBanners error={error} notice={notice} testIdPrefix="secret-refs" />
    </SettingsCard>
  );
}

SecretRefsEditorCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onUpdated: PropTypes.func,
};

function EnvGroupsCard({ deployment, canManage, onUpdated }) {
  const api = useDeploymentsApi();
  const live = liveRevisionOf(deployment);
  const linkedIds = Array.isArray(live?.envGroupIds) ? live.envGroupIds : [];
  // Undefined while they are being read; null when they could not be read.
  const [groups, setGroups] = useState(undefined);
  const [unavailable, setUnavailable] = useState(false);
  const [groupName, setGroupName] = useState("");
  const [groupLines, setGroupLines] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const loadGroups = async () => {
    if (typeof api?.listEnvGroups !== "function") return;
    setError("");
    try {
      const rows = await api.listEnvGroups();
      setGroups(Array.isArray(rows) ? rows : []);
      setUnavailable(false);
    } catch (err) {
      if (!groups && isFeatureUnavailable(err)) {
        setUnavailable(true);
      } else {
        setError(errorText(err, "Failed to load shared environment groups."));
      }
      setGroups((before) => before ?? null);
    }
  };

  useEffect(() => {
    loadGroups();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [api, deployment.id]);

  const handleCreateGroup = async () => {
    if (typeof api?.createEnvGroup !== "function") return;
    const parsed = parseEnvLines(groupLines);
    if (!groupName.trim() || parsed === null) {
      setError("Provide a group name and valid NAME=value lines.");
      return;
    }
    setPending(true);
    setError("");
    setNotice("");
    try {
      await api.createEnvGroup(
        { name: groupName.trim(), set: parsed },
        { idempotencyKey: newIdempotencyKey("envgrp-create") },
      );
      setGroupName("");
      setGroupLines("");
      setNotice("Shared environment group created.");
      await loadGroups();
    } catch (err) {
      setError(errorText(err, "Failed to create environment group."));
    } finally {
      setPending(false);
    }
  };

  const handleToggleLink = async (groupId, currentlyLinked) => {
    if (!live) return;
    const fn = currentlyLinked ? api?.unlinkEnvGroup : api?.linkEnvGroup;
    if (typeof fn !== "function") return;
    setPending(true);
    setError("");
    setNotice("");
    try {
      await fn(
        deployment.id,
        groupId,
        { expectedRevision: live.revision },
        { idempotencyKey: newIdempotencyKey("envgrp-link") },
      );
      setNotice(
        currentlyLinked
          ? "Environment group unlinked; a new revision is deploying."
          : "Environment group linked; a new revision is deploying.",
      );
      onUpdated?.();
      await loadGroups();
    } catch (err) {
      setError(errorText(err, "Failed to update environment group link."));
    } finally {
      setPending(false);
    }
  };

  return (
    <SettingsCard
      title="Shared environment groups"
      description="Reuse named groups of non-secret variables across multiple deployments. Deployment-local variables override group entries."
      testId="settings-env-groups"
    >
      {unavailable ? (
        <Typography typography="s2" color="text.secondary">
          Shared environment groups are not enabled on this server.
        </Typography>
      ) : !groups ? (
        <Unread error={error} />
      ) : (
        <>
          {groups.length === 0 ? (
            <Typography typography="s2" color="text.secondary">
              No shared environment groups in this workspace yet.
            </Typography>
          ) : (
            <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
              {groups.map((grp) => {
                const isLinked = linkedIds.includes(grp.id);
                return (
                  <Box
                    key={grp.id}
                    data-testid={`env-group-row-${grp.id}`}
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
                      <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
                        <Typography typography="s2" fontWeight={600}>
                          {grp.name}
                        </Typography>
                        <Chip
                          size="small"
                          variant="outlined"
                          label={`rev ${grp.revision}`}
                        />
                        {isLinked ? (
                          <Chip
                            size="small"
                            color="success"
                            variant="outlined"
                            label="Linked"
                          />
                        ) : null}
                      </Box>
                      <Typography
                        typography="s3"
                        color="text.secondary"
                        sx={{ fontFamily: MONO_FONT, mt: 0.25 }}
                      >
                        {(grp.names || []).length > 0
                          ? grp.names.join(", ")
                          : "No keys"}
                      </Typography>
                    </Box>
                    {canManage && live && isLinked ? (
                      <DangerButton
                        title={`Unlink ${grp.name}?`}
                        description={unlinkLoss(deployment.name, grp.names)}
                        color="warning"
                        disabled={pending || isBusy(deployment.status)}
                        onConfirm={() => handleToggleLink(grp.id, true)}
                        testId={`env-group-toggle-${grp.id}`}
                      >
                        Unlink
                      </DangerButton>
                    ) : null}
                    {canManage && live && !isLinked ? (
                      <Button
                        size="small"
                        variant="outlined"
                        color="primary"
                        disabled={pending || isBusy(deployment.status)}
                        onClick={() => handleToggleLink(grp.id, false)}
                        data-testid={`env-group-toggle-${grp.id}`}
                      >
                        Link
                      </Button>
                    ) : null}
                  </Box>
                );
              })}
            </Box>
          )}

          {canManage ? (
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
                Create environment group
              </Typography>
              <TextField
                size="small"
                label="Group name"
                placeholder="shared-telemetry"
                value={groupName}
                onChange={(e) => setGroupName(e.target.value)}
                disabled={pending}
                inputProps={{ "data-testid": "env-group-name-input" }}
              />
              <TextField
                {...replayBlockProps()}
                size="small"
                multiline
                minRows={2}
                label="Variables (NAME=value per line)"
                value={groupLines}
                onChange={(e) => setGroupLines(e.target.value)}
                disabled={pending}
                inputProps={{
                  "data-testid": "env-group-lines-input",
                  style: { fontFamily: MONO_FONT },
                }}
              />
              <Box>
                <Button
                  size="small"
                  variant="outlined"
                  color="inherit"
                  disabled={pending}
                  onClick={handleCreateGroup}
                  data-testid="env-group-create-btn"
                >
                  {pending ? "Saving…" : "Create group"}
                </Button>
              </Box>
            </Box>
          ) : null}
        </>
      )}
      <FeedbackBanners
        error={error}
        notice={notice}
        onRefresh={groups ? undefined : loadGroups}
        testIdPrefix="env-groups"
      />
    </SettingsCard>
  );
}

EnvGroupsCard.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onUpdated: PropTypes.func,
};

export default function EnvironmentAdvancedSection({
  deployment,
  canManage,
  onUpdated,
}) {
  const live = liveRevisionOf(deployment);
  const hasRetention = live && Object.prototype.hasOwnProperty.call(live, "retention");

  return (
    <Box
      data-testid="settings-section-env-advanced"
      sx={{ display: "flex", flexDirection: "column", gap: 2 }}
    >
      {!canManage ? <RoleReadOnlyNotice verb="change environment settings" /> : null}
      <LiveEnvEditorCard
        deployment={deployment}
        canManage={canManage}
        onUpdated={onUpdated}
      />
      <SecretRefsEditorCard
        deployment={deployment}
        canManage={canManage}
        onUpdated={onUpdated}
      />
      <EnvGroupsCard
        deployment={deployment}
        canManage={canManage}
        onUpdated={onUpdated}
      />
      {hasRetention ? (
        <SettingsCard
          title="Thread retention"
          description="Configured on the serving revision."
          testId="settings-thread-retention"
        >
          <Typography typography="s2" color="text.secondary">
            {formatThreadRetention(live.retention?.threadTtlMinutes)}
          </Typography>
        </SettingsCard>
      ) : null}
    </Box>
  );
}

EnvironmentAdvancedSection.propTypes = {
  deployment: PropTypes.object.isRequired,
  canManage: PropTypes.bool.isRequired,
  onUpdated: PropTypes.func,
};
