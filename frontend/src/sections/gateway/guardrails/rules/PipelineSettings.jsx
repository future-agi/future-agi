import React, { useEffect, useId, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import FormHelperText from "@mui/material/FormHelperText";
import Link from "@mui/material/Link";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import { paths } from "src/routes/paths";
import { RouterLink } from "src/routes/components";

import GatewayAdminOnly from "../../components/GatewayAdminOnly";
import { fieldRowSx } from "../../components/frame/fieldRow";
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
  return (
    <Box
      role="group"
      aria-label="Fail-open and run mode"
      data-read-only=""
      sx={{ display: "flex", flexDirection: "column", gap: 0.5 }}
    >
      <Box
        sx={{
          display: "flex",
          alignItems: { xs: "flex-start", sm: "center" },
          flexDirection: { xs: "column", sm: "row" },
          gap: 1,
        }}
      >
        <Typography typography="label_md" color="text.primary">
          Mode and fail open
        </Typography>
        <Typography typography="s2" color="text.secondary">
          {storedChip(stored)}
        </Typography>
        <Link
          component={RouterLink}
          href={SETTINGS_HREF}
          typography="s2"
          color="text.link"
          underline="always"
        >
          Change in Settings
        </Link>
      </Box>
      <Typography typography="s3" color="text.secondary">
        {nodePipelineSentence(node)}
      </Typography>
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
  gap: 1.5,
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
      <Typography component="h3" typography="m3">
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
  const helperId = useId();

  return (
    <Box component="section" aria-label="Pipeline" sx={SECTION_SX}>
      <Box>
        <Typography component="h3" typography="m3">
          Pipeline
        </Typography>
        <Typography typography="s2" color="text.secondary">
          Applies to every check above.
        </Typography>
      </Box>
      {/* The helper sits under the whole row, so it runs its full length
          rather than wrapping at the field's width. */}
      <Box>
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1,
            flexWrap: "wrap",
            ...fieldRowSx,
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
            inputProps={{
              min: 100,
              max: 60000,
              step: 100,
              "aria-describedby": helperId,
            }}
            sx={{ width: { xs: "100%", sm: 240 } }}
          />
          {onSaveTimeout && (
            <GatewayAdminOnly allowed={canEdit}>
              <Button
                variant="outlined"
                disabled={!changed || busy || !canEdit}
                onClick={() => onSaveTimeout(parsed)}
              >
                Save timeout
              </Button>
            </GatewayAdminOnly>
          )}
        </Box>
        <FormHelperText id={helperId} error={!valid}>
          {valid
            ? isEmpty
              ? `Using gateway default (${DEFAULT_TIMEOUT_MS} ms). Clear to restore default.`
              : "A check that runs longer than this times out. Clear to use gateway default."
            : "Between 100 and 60000 ms, or leave empty for gateway default."}
        </FormHelperText>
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
