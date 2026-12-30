import React, { useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import FormControlLabel from "@mui/material/FormControlLabel";
import IconButton from "@mui/material/IconButton";
import Switch from "@mui/material/Switch";
import TextField from "@mui/material/TextField";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";

import useReauthNote from "src/sections/omega/shared/reauth/useReauthNote";
import { OMEGA_PART } from "src/sections/omega/shell/rollout";
import { switchoverSentence } from "src/sections/omega/shell/switches";
import { useOmegaPart } from "src/sections/omega/shell/useOmegaPart";

import DeployIcon from "../components/DeployIcon";
import ScalingControlsSection from "../components/ScalingControlsSection";
import { traceRuleOf } from "../lib/observeState";
import { DEFAULT_TRACING, tracesProjectOf } from "../lib/scalingTracing";
import { switchoverWords } from "../lib/switchover";
import ExistingVariables from "./ExistingVariables";
import SecretsField from "./SecretsField";
import TracingField from "./TracingField";
import ValueField from "./ValueField";
import { NO_STUDIO_PAGE } from "../lib/reach";

const SECRETS_HINT =
  "Picked by name from this workspace's vault and injected when the revision starts. Values are never shown here or stored with the deployment. An app that calls a model needs a model key of its own: pick it here, for example OPENAI_API_KEY.";

function Field({ label, hint, children }) {
  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 0.75 }}>
      <Box>
        <Typography
          typography="s1"
          fontWeight="fontWeightMedium"
          color="text.primary"
        >
          {label}
        </Typography>
        {hint && (
          <Typography typography="s2" color="text.secondary">
            {hint}
          </Typography>
        )}
      </Box>
      {children}
    </Box>
  );
}

Field.propTypes = {
  label: PropTypes.node,
  hint: PropTypes.node,
  children: PropTypes.node,
};

function EnvRows({ rows, problems, onChange }) {
  const [visibleIndex, setVisibleIndex] = useState(null);
  const set = (index, patch) =>
    onChange(rows.map((row, i) => (i === index ? { ...row, ...patch } : row)));
  return (
    <Box
      data-testid="env-rows"
      sx={{ display: "flex", flexDirection: "column", gap: 1 }}
    >
      {rows.map((row, index) => (
        <Box
          key={index}
          sx={{
            display: "flex",
            gap: 1,
            alignItems: "flex-start",
            flexWrap: { xs: "wrap", sm: "nowrap" },
          }}
        >
          <TextField
            size="small"
            placeholder="NAME"
            value={row.key}
            onChange={(e) => set(index, { key: e.target.value })}
            error={Boolean(problems[index])}
            helperText={problems[index] || " "}
            inputProps={{
              "aria-label": `Variable ${index + 1} name`,
              spellCheck: false,
            }}
            sx={{
              flex: { xs: "1 1 100%", sm: "0 0 38%" },
              "& input": { fontFamily: "monospace" },
            }}
          />
          <ValueField
            label={`Variable ${index + 1} value`}
            subject={`variable ${index + 1} value`}
            value={row.value}
            visible={visibleIndex === index}
            onToggleVisible={() =>
              setVisibleIndex((current) => (current === index ? null : index))
            }
            onChange={(value) => set(index, { value })}
          />
          <Tooltip title="Remove">
            <IconButton
              aria-label={`Remove variable ${index + 1}`}
              onClick={() => onChange(rows.filter((_, i) => i !== index))}
              sx={{ mt: 0.25 }}
            >
              <DeployIcon name="close" size={16} />
            </IconButton>
          </Tooltip>
        </Box>
      ))}
      {problems.form && (
        <Typography typography="s2" color="error.main" role="alert">
          {problems.form}
        </Typography>
      )}
      <Box>
        <Button
          size="small"
          color="inherit"
          onClick={() => onChange([...rows, { key: "", value: "" }])}
          startIcon={<DeployIcon name="plus" size={16} />}
          data-testid="add-env"
        >
          Add variable
        </Button>
      </Box>
    </Box>
  );
}

EnvRows.propTypes = {
  rows: PropTypes.array.isRequired,
  problems: PropTypes.object.isRequired,
  onChange: PropTypes.func.isRequired,
};

/**
 * What the form knows about the typed name. A name in use starts from that
 * deployment's settings, so the rest of the form waits until they are read, and
 * a check that failed is never taken for "this name is new".
 */
function NameNotice({ lookup, base }) {
  const note = useReauthNote(lookup.error, "");
  if (lookup.state === "failed")
    return (
      <Alert
        severity="error"
        data-testid="name-lookup-failed"
        action={
          note?.action ?? (
            <Button size="small" color="inherit" onClick={lookup.retry}>
              Try again
            </Button>
          )
        }
      >
        {lookup.name
          ? `The settings of ${lookup.name} could not be read, so a new version could lose them.`
          : "The deployments of this workspace could not be read, so the page can't tell if this name is in use."}
      </Alert>
    );
  if (lookup.state === "reading")
    return (
      <Typography typography="s2" color="text.secondary" role="status">
        {lookup.name
          ? `Reading the settings of ${lookup.name}…`
          : "Checking if this name is in use…"}
      </Typography>
    );
  if (!base) return null;
  return (
    <Alert severity="info" data-testid="redeploy-notice">
      The form starts from the settings of {base.name}. What you do not change
      stays as it is.
    </Alert>
  );
}

NameNotice.propTypes = {
  lookup: PropTypes.shape({
    state: PropTypes.oneOf(["ready", "reading", "failed"]).isRequired,
    name: PropTypes.string,
    error: PropTypes.object,
    retry: PropTypes.func,
  }).isRequired,
  base: PropTypes.object,
};

const READY = { state: "ready" };
const RAISED_FOR_STUDIO =
  "Min replicas was raised to 1: the Studio page needs a replica that stays on.";

/** Step 2: name, plain variables, secrets by name, and the Studio page. */
export default function SettingsStep({
  value,
  checks,
  plan,
  replicaLimit,
  limitedBy,
  replicaFiles,
  tracesSent,
  studioPage,
  hostOnly = false,
  grandfatheredMaxReplicas,
  nameLocked,
  existing,
  switchover,
  lookup = READY,
  onChange,
}) {
  const [studioNote, setStudioNote] = useState("");
  const set = (patch) => onChange({ ...value, ...patch });
  const noDowntime = useOmegaPart(OMEGA_PART.DEPLOY_NO_DOWNTIME);

  const handleScalingChange = (scaling) => {
    if (value.studio && (scaling?.minReplicas ?? 0) < 1) {
      setStudioNote(
        studioPage === false
          ? ""
          : "The Studio page was turned off: it needs a replica that stays on, and with scale to zero none does. Turn it on again to keep one.",
      );
      set({ scaling, studio: false });
      return;
    }
    if ((scaling?.minReplicas ?? 0) >= 1 && studioNote.includes("turned off")) {
      setStudioNote("");
    }
    set({ scaling });
  };

  const handleStudioToggle = (checked) => {
    if (checked && value.scaling?.minReplicas < 1) {
      setStudioNote(RAISED_FOR_STUDIO);
      set({
        studio: true,
        scaling: {
          ...value.scaling,
          minReplicas: 1,
        },
      });
      return;
    }
    setStudioNote("");
    set({ studio: checked });
  };

  const nextRevision = existing ? existing.revisionCount + 1 : 1;
  // The list does not say how a new revision takes over, only the deployment's
  // own detail does. Until that is read nothing is promised or announced.
  const callersNotice = switchover
    ? switchoverWords(switchover.mode, nextRevision) ||
      switchoverSentence(noDowntime && !switchover.briefGap, nextRevision)
    : "";

  const layout = {
    display: "flex",
    flexDirection: "column",
    gap: 3,
    maxWidth: 720,
  };
  const nameField = (
    <Field
      label="Name"
      hint={
        existing
          ? `Deploys revision ${nextRevision} of ${existing.name}. ${callersNotice}`.trim()
          : "Lowercase letters, digits and dashes. Deploying again under the same name adds a revision."
      }
    >
      <TextField
        size="small"
        value={value.name}
        disabled={nameLocked}
        onChange={(e) => set({ name: e.target.value.trim() })}
        error={Boolean(checks.nameError)}
        helperText={checks.nameError}
        inputProps={{
          "aria-label": "Deployment name",
          spellCheck: false,
          "data-testid": "deployment-name",
        }}
        sx={{ maxWidth: 360, "& input": { fontFamily: "monospace" } }}
      />
    </Field>
  );
  if (lookup.state !== "ready")
    return (
      <Box sx={layout}>
        {nameField}
        <NameNotice lookup={lookup} />
      </Box>
    );

  return (
    <Box sx={layout}>
      {nameField}
      <NameNotice lookup={lookup} base={value.base} />
      {value.name && value.leftOut?.length > 0 && (
        <Alert severity="info" data-testid="changes-left-out">
          You changed {new Intl.ListFormat("en").format(value.leftOut)} before
          this name was chosen. That does not apply to {value.name}; change it
          here if you want it.
        </Alert>
      )}
      <Field
        label="Environment variables"
        hint="Plain settings the project reads at start. They are stored with the revision, and its page shows their names only; put secrets in the vault instead."
      >
        <ExistingVariables
          base={value.base}
          variables={value.variables || []}
          rows={value.rows}
          problems={checks.variableProblems || {}}
          onChange={(variables) => set({ variables })}
        />
        <EnvRows
          rows={value.rows}
          problems={checks.rowProblems}
          onChange={(rows) => set({ rows })}
        />
      </Field>
      <SecretsField
        selected={value.secretRefs}
        onChange={(secretRefs) => set({ secretRefs })}
        renderField={(body) => (
          <Field label="Secrets" hint={SECRETS_HINT}>
            {body}
          </Field>
        )}
      />
      <ScalingControlsSection
        value={value.scaling || undefined}
        plan={plan}
        limit={replicaLimit}
        limitedBy={limitedBy}
        grandfatheredMaxReplicas={grandfatheredMaxReplicas}
        replicaFiles={replicaFiles}
        hostOnly={hostOnly}
        problems={checks.scalingProblems}
        onChange={handleScalingChange}
      />
      <TracingField
        value={value.tracing || DEFAULT_TRACING}
        projectName={
          value.base?.observe?.projectName || tracesProjectOf(value.name)
        }
        sent={tracesSent}
        savedOn={value.base?.observe?.enabled === true}
        rule={traceRuleOf(value.base)}
        onChange={(tracing) => set({ tracing })}
      />
      {/* Offered only where somebody can open it, or where it is on already. */}
      {(studioPage !== false || value.studio) && (
        <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
          <FormControlLabel
            control={
              <Switch
                checked={value.studio}
                onChange={(e) => handleStudioToggle(e.target.checked)}
                inputProps={{ "aria-label": "Serve the Studio page" }}
              />
            }
            label={
              <Box>
                <Typography typography="s1" fontWeight="fontWeightMedium">
                  Serve the Studio page
                </Typography>
                <Typography typography="s2" color="text.secondary">
                  {studioPage === false
                    ? NO_STUDIO_PAGE
                    : "A page at the deployment's address where you can run its entries. It asks for the access token, and it needs a replica that stays on."}
                </Typography>
              </Box>
            }
            sx={{
              alignItems: "flex-start",
              m: 0,
              gap: 1,
              "& .MuiSwitch-root": { mt: -0.5 },
            }}
          />
          {(studioNote || value.raisedForStudio) && (
            <Alert severity="info" data-testid="studio-min-replicas-note">
              {studioNote || RAISED_FOR_STUDIO}
            </Alert>
          )}
          {checks.studioError && (
            <Alert severity="error" data-testid="studio-scaling-error">
              {checks.studioError}
            </Alert>
          )}
        </Box>
      )}
    </Box>
  );
}

SettingsStep.propTypes = {
  value: PropTypes.shape({
    /** The deployment this adds a version to (lib/redeploy.js), or null. */
    base: PropTypes.object,
    name: PropTypes.string.isRequired,
    rows: PropTypes.array.isRequired,
    variables: PropTypes.array,
    secretRefs: PropTypes.arrayOf(PropTypes.string).isRequired,
    studio: PropTypes.bool.isRequired,
    scaling: PropTypes.object,
    tracing: PropTypes.object,
    /** What was changed for another deployment and does not count here. */
    leftOut: PropTypes.arrayOf(PropTypes.string),
    /** The minimum is 1 only because the Studio page needs it. */
    raisedForStudio: PropTypes.bool,
  }).isRequired,
  checks: PropTypes.object.isRequired,
  /** The workspace's plan, or null when there is none to read. */
  plan: PropTypes.string,
  /** What the server allows (lib/useDeploymentLimits.js). */
  replicaLimit: PropTypes.number,
  /** Whose limit that is, "server" or "plan", when the server says so. */
  limitedBy: PropTypes.string,
  /** What the server says about files (lib/replicaFiles.js). */
  replicaFiles: PropTypes.object,
  /** Whether traces can reach Observe (lib/observeState.js). */
  tracesSent: PropTypes.bool,
  /** The deployment that gets a new version has no public address. */
  /** False where nobody can open the Studio page of a deployment. */
  studioPage: PropTypes.bool,
  hostOnly: PropTypes.bool,
  grandfatheredMaxReplicas: PropTypes.number,
  nameLocked: PropTypes.bool,
  existing: PropTypes.object,
  /** How a new revision of it takes over (lib/redeploy.js); absent until it is read. */
  switchover: PropTypes.shape({
    mode: PropTypes.string.isRequired,
    briefGap: PropTypes.bool,
  }),
  lookup: NameNotice.propTypes.lookup,
  onChange: PropTypes.func.isRequired,
};
