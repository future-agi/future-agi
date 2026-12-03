import PropTypes from "prop-types";
import { MenuItem, Stack, TextField, Typography } from "@mui/material";
import {
  AGENT_VERSIONS_COPY,
  RUN_DIALOG_COPY as COPY,
} from "../workspace.constants";
import { MAX_TRIALS, MIN_TRIALS } from "../scenarios/trialsLimits";
import PlanRow from "./PlanRow";
import { named } from "../agents/agentVersionStatus";
import { RUN_PLAN_COPY } from "./readiness/readiness.constants";

const PICKER_SX = {
  minWidth: 120,
  "& .MuiInputBase-root": { typography: "s1" },
  "& .MuiInputBase-input": { py: 0.5 },
};
const SPLITS = ["train", "test"];
const ALL = "all";

// Why an agent version isn't offered: its check failed or still runs, else it can't be run yet.
const whyNotOffered = (version) =>
  ["failed", "pending"].includes(version.preflightStatus)
    ? AGENT_VERSIONS_COPY.preflight[version.preflightStatus]
    : RUN_PLAN_COPY.cantRunYet;

const optionLabel = (version) =>
  version.isDefault ? `${named(version)} (${COPY.default})` : named(version);

/** The run plan's picker of one piece's version (agent, environment or scenarios). */
export function VersionPickerRow({
  piece,
  agentName,
  value,
  options,
  unoffered = [],
  disabled = false,
  errorText = null,
  onChange,
}) {
  return (
    <PlanRow
      label={RUN_PLAN_COPY.pickers[piece]}
      labelId={`run-pick-${piece}-label`}
      htmlFor={`run-pick-${piece}`}
    >
      <Stack direction="row" spacing={1} alignItems="center" minWidth={0}>
        {piece === "agent" && agentName && (
          <Typography noWrap sx={{ typography: "s1", minWidth: 0 }}>
            {agentName}
          </Typography>
        )}
        <TextField
          id={`run-pick-${piece}`}
          select
          size="small"
          value={value || ""}
          onChange={(e) => onChange(e.target.value)}
          disabled={!options.length || disabled}
          SelectProps={{
            labelId: `run-pick-${piece}-label`,
            displayEmpty: true,
            renderValue: (id) => {
              const version = options.find((one) => one.id === id);
              return version ? optionLabel(version) : COPY.none;
            },
          }}
          error={Boolean(errorText)}
          helperText={errorText || undefined}
          sx={PICKER_SX}
        >
          {options.map((version) => (
            <MenuItem key={version.id} value={version.id}>
              {optionLabel(version)}
            </MenuItem>
          ))}
          {unoffered.map((version) => (
            <MenuItem key={version.id} value={version.id} disabled>
              {`${named(version)} · ${whyNotOffered(version)}`}
            </MenuItem>
          ))}
        </TextField>
      </Stack>
    </PlanRow>
  );
}

VersionPickerRow.propTypes = {
  piece: PropTypes.oneOf(["agent", "environment", "suite"]).isRequired,
  // The agent the environment tests, named beside the agent picker.
  agentName: PropTypes.string,
  value: PropTypes.string,
  options: PropTypes.array.isRequired,
  // Agent versions a run can't take yet: listed greyed, with why, so none looks missing.
  unoffered: PropTypes.array,
  disabled: PropTypes.bool,
  // A refusal that names this picker.
  errorText: PropTypes.string,
  onChange: PropTypes.func.isRequired,
};

/** The locked pair's split: all scenarios, or its train or test split. */
export function SplitRow({ lockedVersion, value, line, disabled, onChange }) {
  return (
    <PlanRow
      label={COPY.split.label}
      labelId="run-split-label"
      htmlFor="run-split"
      detail={line}
    >
      <TextField
        id="run-split"
        select
        size="small"
        value={value || ALL}
        onChange={(e) =>
          onChange(e.target.value === ALL ? null : e.target.value)
        }
        disabled={disabled}
        SelectProps={{ labelId: "run-split-label" }}
        sx={PICKER_SX}
      >
        <MenuItem value={ALL}>{COPY.split.all}</MenuItem>
        {SPLITS.map((one) => (
          <MenuItem key={one} value={one}>
            {COPY.split.option(one, lockedVersion[one])}
          </MenuItem>
        ))}
      </TextField>
    </PlanRow>
  );
}

SplitRow.propTypes = {
  lockedVersion: PropTypes.object.isRequired,
  value: PropTypes.string,
  // Under the picker: the whole split's lock and count.
  line: PropTypes.node,
  disabled: PropTypes.bool,
  // (split or null for all scenarios)
  onChange: PropTypes.func.isRequired,
};

/** Trials per scenario, with the conversations they make beside it. */
export function TrialsRow({ trials, scenarioCount, disabled, onChange }) {
  return (
    <PlanRow label={RUN_PLAN_COPY.trialsLabel} htmlFor="run-trials">
      <Stack direction="row" spacing={1} alignItems="center" minWidth={0}>
        <TextField
          id="run-trials"
          type="number"
          size="small"
          value={trials}
          onChange={(e) => {
            const next = Math.floor(Number(e.target.value));
            if (next >= MIN_TRIALS && next <= MAX_TRIALS) onChange?.(next);
          }}
          disabled={!onChange || disabled}
          inputProps={{ min: MIN_TRIALS, max: MAX_TRIALS, step: 1 }}
          sx={{
            width: 72,
            "& .MuiInputBase-root": { typography: "s1" },
            "& .MuiInputBase-input": { py: 0.5, textAlign: "right" },
          }}
        />
        {scenarioCount != null && (
          <Typography noWrap sx={{ typography: "s1", color: "text.secondary" }}>
            {RUN_PLAN_COPY.trialsTotal(scenarioCount, trials)}
          </Typography>
        )}
      </Stack>
    </PlanRow>
  );
}

TrialsRow.propTypes = {
  trials: PropTypes.number.isRequired,
  scenarioCount: PropTypes.number,
  disabled: PropTypes.bool,
  // (n) when trials change; without it the field is read only.
  onChange: PropTypes.func,
};
