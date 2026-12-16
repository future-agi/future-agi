import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Link from "@mui/material/Link";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import { paths } from "src/routes/paths";
import { RouterLink } from "src/routes/components";

import GatewayAdminOnly from "../../components/GatewayAdminOnly";
import InfoTip from "../../components/InfoTip";
import { nodePipelineSentence } from "../../utils/guardrailPipeline";
import RequestRoutesCard from "../RequestRoutesCard";

const DEFAULT_TIMEOUT_MS = 5000;

/**
 * The section-wide settings. The gateway applies the org's check timeout
 * (guardrails/plugin.go reads Guardrails.TimeoutMs), and the org's own
 * fail-open and parallel/sequential mode. This page shows the organization's
 * stored mode and fail open read-only, with a link to Settings, where they
 * are changed. Fail open the organization never stored is off: the platform
 * pushes it off, so its checks never follow the gateway's own fail open.
 * Which requests the checks on the request read is listed route by route
 * (RequestRoutesCard).
 */
// The organization's stored mode and fail open, read as the gateway reads
// them: a stored mode other than sequential runs in parallel, and a stored
// fail open is on only when it says on. A setting the organization never
// stored is null, as with no stored section.
function storedPipeline(guardrails) {
  if (!guardrails || typeof guardrails !== "object") {
    return { mode: null, fail_open: null };
  }
  const mode = guardrails.pipeline_mode ?? guardrails.pipelineMode;
  const failOpen = guardrails.fail_open ?? guardrails.failOpen;
  return {
    mode: !mode ? null : mode === "sequential" ? "sequential" : "parallel",
    fail_open:
      failOpen === undefined || failOpen === null
        ? null
        : [true, "true"].includes(failOpen),
  };
}

// A fail open the organization never set is off: the platform pushes it off,
// whatever the gateway's own fail open is.
function storedChip(stored) {
  const mode = !stored.mode
    ? "Mode not set"
    : stored.mode === "sequential"
      ? "Sequential"
      : "Parallel";
  if (stored.fail_open !== null) {
    return `${mode} · Fail open ${stored.fail_open ? "on" : "off"}`;
  }
  return `${mode} · Fail open not set (off)`;
}

const SETTINGS_HREF = `${paths.dashboard.gateway.settings}/org-config`;

// The organization's mode and fail open, read-only here (data-read-only):
// they are changed in Settings. The sentence is always the gateway's
// default, which applies only to the checks in its own configuration.
function NodePipelineRow({ node, stored }) {
  // One line: the setting, its value as plain text (a setting, not a
  // status), and the link to change it. The gateway's own default for the
  // checks in its configuration is detail, kept in the tooltip.
  return (
    <Box
      role="group"
      aria-label="Fail-open and run mode"
      data-read-only=""
      sx={{
        display: "flex",
        alignItems: { xs: "flex-start", sm: "center" },
        flexDirection: { xs: "column", sm: "row" },
        columnGap: 1,
        rowGap: 0.5,
      }}
    >
      <Box sx={{ display: "flex", alignItems: "center", gap: 0.25 }}>
        <Typography
          typography="s1"
          fontWeight="fontWeightMedium"
          color="text.primary"
        >
          Mode and fail open
        </Typography>
        <InfoTip
          title={nodePipelineSentence(node)}
          label="How this gateway runs its own checks"
          data-testid="node-pipeline-sentence"
        />
      </Box>
      <Typography
        typography="s1"
        color="text.secondary"
        data-testid="stored-pipeline"
      >
        {storedChip(stored)}
      </Typography>
      <Link
        component={RouterLink}
        href={SETTINGS_HREF}
        typography="s1"
        color="text.link"
        underline="always"
      >
        Change in Settings
      </Link>
    </Box>
  );
}

NodePipelineRow.propTypes = {
  node: PropTypes.object,
  stored: PropTypes.shape({
    mode: PropTypes.string,
    fail_open: PropTypes.bool,
  }).isRequired,
};

const SECTION_SX = {
  display: "flex",
  flexDirection: "column",
  gap: 2,
  p: 2,
  border: "1px solid",
  borderColor: "divider",
  borderRadius: 1,
  backgroundColor: "background.paper",
};

/**
 * How checks would run, for an organization with none: its stored mode and
 * fail open (an unset fail open is off), the gateway's sentence for its own
 * checks, and no timeout (there is no check to time out).
 */
export function NodePipelineNote({ nodePipeline, guardrails }) {
  return (
    <Box component="section" aria-label="Pipeline" sx={SECTION_SX}>
      <Typography typography="s1" fontWeight="fontWeightMedium">
        Pipeline
      </Typography>
      <NodePipelineRow
        node={nodePipeline}
        stored={storedPipeline(guardrails)}
      />
    </Box>
  );
}

NodePipelineNote.propTypes = {
  // GET config guardrail_pipeline, as for PipelineSettings.
  nodePipeline: PropTypes.object,
  // The organization's stored guardrails section, as for PipelineSettings.
  guardrails: PropTypes.object,
};

export default function PipelineSettings({
  guardrails,
  onSaveTimeout,
  onTimeoutChange,
  busy,
  nodePipeline,
  canEdit = true,
}) {
  const stored = guardrails?.timeout_ms ?? guardrails?.timeoutMs;
  const currentStored =
    stored === undefined || stored === null || stored === ""
      ? null
      : Number(stored);
  const [timeout, setTimeoutValue] = useState(
    currentStored == null ? "" : String(currentStored),
  );

  useEffect(() => {
    setTimeoutValue(currentStored == null ? "" : String(currentStored));
  }, [currentStored]);

  const isEmpty = timeout.trim() === "";
  const parsed = isEmpty ? null : Number(timeout);
  const valid =
    isEmpty || (Number.isInteger(parsed) && parsed >= 100 && parsed <= 60000);
  const changed = valid && parsed !== currentStored;

  return (
    <Box component="section" aria-label="Pipeline" sx={SECTION_SX}>
      <Box>
        <Typography typography="s1" fontWeight="fontWeightMedium">
          Pipeline
        </Typography>
        <Typography typography="s2" color="text.secondary">
          Applies to every check above.
        </Typography>
      </Box>
      <Box
        sx={{
          display: "flex",
          // The button lines up with the input, under the field's label.
          alignItems: valid && isEmpty ? "flex-end" : "flex-start",
          gap: 1,
          flexWrap: "wrap",
        }}
      >
        <TextField
          size="small"
          type="number"
          label="Check timeout (ms)"
          placeholder={`${DEFAULT_TIMEOUT_MS} (gateway default)`}
          value={timeout}
          onChange={(event) => {
            const next = event.target.value;
            setTimeoutValue(next);
            if (!onTimeoutChange) return;
            if (next.trim() === "") {
              onTimeoutChange(null);
              return;
            }
            // In a draft (the org-config editor) a valid value goes straight
            // into the draft; the editor's own Save stores it.
            const n = Number(next);
            if (Number.isInteger(n) && n >= 100 && n <= 60000) {
              onTimeoutChange(n);
            }
          }}
          error={!valid}
          disabled={!canEdit}
          // The placeholder already says an empty field uses the gateway
          // default; the helper speaks only when there is more to say.
          helperText={
            valid
              ? isEmpty
                ? undefined
                : "Clear to use the gateway default."
              : "Between 100 and 60000 ms, or leave empty for gateway default."
          }
          inputProps={{ min: 100, max: 60000, step: 100 }}
          sx={{ width: { xs: "100%", sm: 240 } }}
        />
        {onSaveTimeout && (
          <GatewayAdminOnly allowed={canEdit}>
            {/* Beside the field, at the input's height, and only enabled
                when the value changed. */}
            <Button
              variant="outlined"
              size="small"
              disabled={!changed || busy || !canEdit}
              onClick={() => onSaveTimeout(parsed)}
              sx={{ height: 32, ...(!(valid && isEmpty) && { mt: 3 }) }}
            >
              Save timeout
            </Button>
          </GatewayAdminOnly>
        )}
      </Box>
      <NodePipelineRow
        node={nodePipeline}
        stored={storedPipeline(guardrails)}
      />
      <RequestRoutesCard />
    </Box>
  );
}

PipelineSettings.propTypes = {
  guardrails: PropTypes.object,
  onSaveTimeout: PropTypes.func,
  onTimeoutChange: PropTypes.func,
  busy: PropTypes.bool,
  // GET config guardrail_pipeline: {enabled, fail_open, mode}, how this
  // gateway runs an organization's checks; absent when it does not say.
  nodePipeline: PropTypes.object,
  // Owner or Admin (useGatewayAdmin): only they may change the timeout.
  canEdit: PropTypes.bool,
};
