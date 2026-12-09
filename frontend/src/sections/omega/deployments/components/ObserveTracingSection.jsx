import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import ButtonGroup from "@mui/material/ButtonGroup";
import Chip from "@mui/material/Chip";
import Collapse from "@mui/material/Collapse";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import FormControlLabel from "@mui/material/FormControlLabel";
import MenuItem from "@mui/material/MenuItem";
import Switch from "@mui/material/Switch";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import LoadingButton from "@mui/lab/LoadingButton";
import { alpha } from "@mui/material/styles";

import { ClosableDialog } from "src/components/custom-dialog";

import {
  useCreateObserveProject,
  useObserveProjects,
} from "../api/observeProjectsApi";
import {
  DEFAULT_TRACING,
  SAMPLING_OPTIONS,
  TRACING_COST_SHIELD_COPY,
  autoInjectedOtlpVars,
  defaultObserveProjectName,
  normalizeTracing,
  tracingProblems,
} from "../lib/scalingTracing";

const MONO = '"JetBrains Mono", "SFMono-Regular", Menlo, Consolas, monospace';

/**
 * Compact inline modal for creating a real Observe project on :4301,
 * invalidating the Observe projects cache, and auto-selecting it.
 */
export function CreateObserveProjectDialog({
  open,
  onClose,
  defaultName = "deploy-agent",
  onCreated,
}) {
  const [name, setName] = useState(defaultName);
  const [projectType, setProjectType] = useState("observe");
  const [description, setDescription] = useState("");
  const [error, setError] = useState("");
  const createMutation = useCreateObserveProject();

  useEffect(() => {
    if (open) {
      setName(defaultName);
      setProjectType("observe");
      setDescription("");
      setError("");
    }
  }, [defaultName, open]);

  const handleSubmit = async (e) => {
    e.preventDefault();
    const trimmed = name.trim();
    if (!trimmed) {
      setError("Enter a project name.");
      return;
    }
    setError("");
    try {
      const created = await createMutation.mutateAsync({
        name: trimmed,
        projectType,
        description,
      });
      onCreated(created);
      onClose();
    } catch (err) {
      setError(
        err?.response?.data?.message ||
          err?.message ||
          "Could not create Observe project.",
      );
    }
  };

  return (
    <ClosableDialog
      open={open}
      onClose={createMutation.isPending ? undefined : onClose}
      maxWidth="xs"
      fullWidth
      data-testid="create-observe-project-dialog"
    >
      <Box component="form" onSubmit={handleSubmit}>
        <DialogTitle>
          <Typography typography="m1" fontWeight={600}>
            Create Observe Project
          </Typography>
          <Typography typography="s3" color="text.secondary">
            Traces from this deployment will stream directly into this project.
          </Typography>
        </DialogTitle>
        <DialogContent
          sx={{ display: "flex", flexDirection: "column", gap: 2, pt: 1 }}
        >
          <TextField
            autoFocus
            size="small"
            label="Project name"
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="deploy-my-agent"
            inputProps={{ "data-testid": "create-project-name-input" }}
            fullWidth
            required
          />
          <TextField
            select
            size="small"
            label="Project type"
            value={projectType}
            onChange={(e) => setProjectType(e.target.value)}
            inputProps={{ "data-testid": "create-project-type-select" }}
            fullWidth
          >
            <MenuItem value="observe">Observe (Production traces)</MenuItem>
            <MenuItem value="experiment">Experiment (Evaluation runs)</MenuItem>
          </TextField>
          <TextField
            size="small"
            label="Description (optional)"
            value={description}
            onChange={(e) => setDescription(e.target.value)}
            placeholder="Traces & spans for deployed agent"
            inputProps={{ "data-testid": "create-project-desc-input" }}
            multiline
            minRows={2}
            fullWidth
          />
          {error && <Alert severity="error">{error}</Alert>}
        </DialogContent>
        <DialogActions sx={{ px: 3, pb: 2 }}>
          <Button
            size="small"
            color="inherit"
            onClick={onClose}
            disabled={createMutation.isPending}
          >
            Cancel
          </Button>
          <LoadingButton
            type="submit"
            size="small"
            variant="contained"
            loading={createMutation.isPending}
            disabled={!name.trim()}
            data-testid="create-project-submit-btn"
          >
            Create project
          </LoadingButton>
        </DialogActions>
      </Box>
    </ClosableDialog>
  );
}

CreateObserveProjectDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  defaultName: PropTypes.string,
  onCreated: PropTypes.func.isRequired,
};

/**
 * Reusable Observe Project Picker + Sampling Rate Segmented Toggle.
 * Used inside ObserveTracingSection (Wizard & Settings) and Traces & Runs enablement card.
 */
export function TracingProjectAndSamplingFields({
  value,
  onChange,
  deploymentName = "",
  disabled = false,
  error = "",
  projectsOverride = null,
}) {
  const [createOpen, setCreateOpen] = useState(false);
  const projectsQuery = useObserveProjects({ enabled: !projectsOverride });
  const projects = projectsOverride || projectsQuery.data || [];
  const tracing = normalizeTracing(value);

  // Auto-select the first available project if enabled and none selected yet
  useEffect(() => {
    if (
      tracing.enabled &&
      !tracing.projectId &&
      projects.length > 0
    ) {
      onChange({
        ...tracing,
        projectId: projects[0].id,
        projectName: projects[0].name,
      });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tracing.enabled, tracing.projectId, projects.length]);

  const handleProjectChange = (projectId) => {
    const matched = projects.find((p) => p.id === projectId);
    onChange({
      ...tracing,
      projectId,
      projectName: matched?.name || projectId,
    });
  };

  const hasSelectedInList =
    !tracing.projectId || projects.some((p) => p.id === tracing.projectId);

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 2, minWidth: 0 }}>
      {/* Observe Project Selector + Inline + Create new project */}
      <Box sx={{ display: "flex", flexDirection: "column", gap: 0.75 }}>
        <Typography typography="s3" fontWeight={600} color="text.secondary">
          Observe project
        </Typography>
        <Box
          sx={{
            display: "flex",
            gap: 1,
            alignItems: "flex-start",
            flexWrap: "wrap",
          }}
        >
          <TextField
            select
            size="small"
            value={tracing.projectId || ""}
            onChange={(e) => handleProjectChange(e.target.value)}
            disabled={disabled}
            error={Boolean(error)}
            helperText={
              error ||
              (projectsQuery.isLoading
                ? "Loading Observe projects…"
                : "Select an existing project or create one inline.")
            }
            SelectProps={{
              displayEmpty: true,
            }}
            inputProps={{
              "aria-label": "Observe project",
              "data-testid": "tracing-project-select",
            }}
            sx={{ flex: "1 1 220px", minWidth: 0 }}
          >
            <MenuItem value="" disabled>
              {projects.length === 0
                ? "No Observe projects yet — create one"
                : "Select an Observe project"}
            </MenuItem>
            {!hasSelectedInList && tracing.projectId && (
              <MenuItem value={tracing.projectId}>
                {tracing.projectName || tracing.projectId}
              </MenuItem>
            )}
            {projects.map((p) => (
              <MenuItem key={p.id} value={p.id}>
                {p.name}
              </MenuItem>
            ))}
          </TextField>

          <Button
            size="medium"
            variant="outlined"
            color="primary"
            disabled={disabled}
            onClick={() => setCreateOpen(true)}
            data-testid="tracing-create-project-btn"
            sx={{
              whiteSpace: "nowrap",
              flexShrink: 0,
            }}
          >
            + Create new project
          </Button>
        </Box>
      </Box>

      {/* Sampling Rate Segmented Toggle */}
      <Box sx={{ display: "flex", flexDirection: "column", gap: 0.75 }}>
        <Typography typography="s3" fontWeight={600} color="text.secondary">
          Sampling rate
        </Typography>
        <Box sx={{ display: "flex", flexWrap: "wrap", gap: 1 }}>
          <ButtonGroup
            size="small"
            variant="outlined"
            disabled={disabled}
            aria-label="Tracing sampling rate"
            sx={{ flexWrap: "wrap" }}
          >
            {SAMPLING_OPTIONS.map((opt) => {
              const active = tracing.sampleRate === opt.value;
              return (
                <Button
                  key={opt.key}
                  data-testid={`tracing-sample-${opt.key}`}
                  variant={active ? "contained" : "outlined"}
                  color={active ? "primary" : "inherit"}
                  onClick={() => onChange({ ...tracing, sampleRate: opt.value })}
                  sx={{
                    fontVariantNumeric: "tabular-nums",
                  }}
                >
                  {opt.label}
                </Button>
              );
            })}
          </ButtonGroup>
        </Box>
        <Typography
          typography="s3"
          color="text.secondary"
          data-testid="tracing-cost-shield-caption"
          sx={{ fontVariantNumeric: "tabular-nums" }}
        >
          {TRACING_COST_SHIELD_COPY}
        </Typography>
      </Box>

      <CreateObserveProjectDialog
        open={createOpen}
        onClose={() => setCreateOpen(false)}
        defaultName={defaultObserveProjectName(deploymentName)}
        onCreated={(created) => {
          onChange({
            ...tracing,
            enabled: true,
            projectId: created.id,
            projectName: created.name,
          });
        }}
      />
    </Box>
  );
}

TracingProjectAndSamplingFields.propTypes = {
  value: PropTypes.object,
  onChange: PropTypes.func.isRequired,
  deploymentName: PropTypes.string,
  disabled: PropTypes.bool,
  error: PropTypes.string,
  projectsOverride: PropTypes.array,
};

/**
 * Opt-In Observe Tracing Card for Create Deployment Step 2 & Detail Settings tab.
 */
export default function ObserveTracingSection({
  value,
  onChange,
  deploymentName = "",
  problems: externalProblems,
  onSave,
  saving = false,
  dirty = false,
  savedNotice = "",
  saveError = "",
  disabled = false,
  projectsOverride = null,
  testId = "observe-tracing-section",
}) {
  const [showOtlp, setShowOtlp] = useState(false);
  const tracing = normalizeTracing(value || DEFAULT_TRACING);
  const problems = externalProblems || tracingProblems(tracing);
  const hasProblems = Object.keys(problems).length > 0;
  const otlpVars = autoInjectedOtlpVars(tracing);

  return (
    <Box
      data-testid={testId}
      sx={{
        p: { xs: 2, sm: 2.5 },
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1.5,
        bgcolor: "background.paper",
        display: "flex",
        flexDirection: "column",
        gap: 2,
        minWidth: 0,
      }}
    >
      {/* Header + Enable Tracing Switch */}
      <Box
        sx={{
          display: "flex",
          alignItems: "flex-start",
          justifyContent: "space-between",
          gap: 1.5,
          flexWrap: "wrap",
        }}
      >
        <Box sx={{ minWidth: 0, flex: "1 1 240px" }}>
          <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }}>
            <Typography typography="s1" fontWeight={600} color="text.primary">
              Observe Tracing
            </Typography>
            <Chip
              size="small"
              data-testid="tracing-status-badge"
              label={tracing.enabled ? "Enabled · OTLP auto-injected" : "Off · $0 zero-retention"}
              sx={(theme) => ({
                fontWeight: 600,
                fontVariantNumeric: "tabular-nums",
                bgcolor: alpha(
                  tracing.enabled
                    ? theme.palette.success.main
                    : theme.palette.text.secondary,
                  0.12,
                ),
                color: tracing.enabled ? "success.main" : "text.secondary",
              })}
            />
          </Box>
          <Typography typography="s3" color="text.secondary" sx={{ mt: 0.25 }}>
            {tracing.enabled
              ? "Auto-injects OTLP credentials and streams spans into your Observe project."
              : "Default OFF ($0 zero-retention). Basic health checks and replica metrics still work."}
          </Typography>
        </Box>

        <FormControlLabel
          control={
            <Switch
              checked={tracing.enabled}
              disabled={disabled}
              onChange={(e) =>
                onChange({ ...tracing, enabled: e.target.checked })
              }
              inputProps={{
                "aria-label": "Enable Tracing",
                "data-testid": "tracing-enable-switch",
              }}
            />
          }
          label={
            <Typography typography="s2" fontWeight={600}>
              Enable Tracing
            </Typography>
          }
          sx={{ m: 0, flexShrink: 0 }}
        />
      </Box>

      {/* Expanded controls when Tracing is ON */}
      <Collapse in={tracing.enabled} unmountOnExit>
        <Box
          sx={{
            display: "flex",
            flexDirection: "column",
            gap: 2,
            pt: 1.5,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          <TracingProjectAndSamplingFields
            value={tracing}
            onChange={onChange}
            deploymentName={deploymentName}
            disabled={disabled}
            error={problems.projectId}
            projectsOverride={projectsOverride}
          />

          {/* Compact Auto-Injected OTLP Preview chip/accordion */}
          <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
            <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }}>
              <Chip
                size="small"
                variant="outlined"
                onClick={() => setShowOtlp((v) => !v)}
                label={
                  showOtlp
                    ? "Hide auto-injected OTLP env vars"
                    : "Auto-injected OTLP preview (3 vars · zero manual setup)"
                }
                data-testid="tracing-otlp-preview-toggle"
                sx={{ cursor: "pointer" }}
              />
            </Box>
            <Collapse in={showOtlp}>
              <Box
                data-testid="tracing-otlp-preview-panel"
                sx={(theme) => ({
                  p: 1.5,
                  borderRadius: 1,
                  border: "1px solid",
                  borderColor: "divider",
                  bgcolor:
                    theme.palette.mode === "dark"
                      ? alpha(theme.palette.common.white, 0.03)
                      : alpha(theme.palette.common.black, 0.025),
                  display: "flex",
                  flexDirection: "column",
                  gap: 0.5,
                })}
              >
                {otlpVars.map((v) => (
                  <Box
                    key={v.key}
                    sx={{
                      display: "flex",
                      justifyContent: "space-between",
                      gap: 1.5,
                      flexWrap: "wrap",
                    }}
                  >
                    <Typography
                      typography="s3"
                      sx={{ fontFamily: MONO, fontWeight: 600 }}
                    >
                      {v.key}
                    </Typography>
                    <Typography
                      typography="s3"
                      color="text.secondary"
                      sx={{ fontFamily: MONO, overflowWrap: "anywhere" }}
                    >
                      {v.value}
                    </Typography>
                  </Box>
                ))}
              </Box>
            </Collapse>
          </Box>
        </Box>
      </Collapse>

      {saveError && <Alert severity="error">{saveError}</Alert>}
      {savedNotice && <Alert severity="success">{savedNotice}</Alert>}

      {onSave && (
        <Box sx={{ display: "flex", justifyContent: "flex-end" }}>
          <LoadingButton
            size="small"
            variant="contained"
            loading={saving}
            disabled={disabled || !dirty || hasProblems}
            onClick={() => onSave(tracing)}
            data-testid="tracing-save-btn"
          >
            Save tracing settings
          </LoadingButton>
        </Box>
      )}
    </Box>
  );
}

ObserveTracingSection.propTypes = {
  value: PropTypes.shape({
    enabled: PropTypes.bool,
    projectId: PropTypes.string,
    projectName: PropTypes.string,
    sampleRate: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
  }),
  onChange: PropTypes.func.isRequired,
  deploymentName: PropTypes.string,
  problems: PropTypes.object,
  onSave: PropTypes.func,
  saving: PropTypes.bool,
  dirty: PropTypes.bool,
  savedNotice: PropTypes.string,
  saveError: PropTypes.string,
  disabled: PropTypes.bool,
  projectsOverride: PropTypes.array,
  testId: PropTypes.string,
};
