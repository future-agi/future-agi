import { useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import { MenuItem, Stack, TextField, Typography } from "@mui/material";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import {
  AGENT_VERSIONS_COPY,
  RUN_DIALOG_COPY as COPY,
} from "../workspace.constants";
import {
  MAX_TRIALS,
  MIN_TRIALS,
  trialsProblem,
} from "../scenarios/trialsLimits";
import PlanRow from "./PlanRow";
import { named } from "../agents/agentVersionStatus";
import { RUN_PLAN_COPY } from "./readiness/readiness.constants";

const PICKER_SX = {
  minWidth: 120,
  "& .MuiInputBase-root": { typography: "s1" },
  "& .MuiInputBase-input": { py: 0.5 },
};
const SPLITS = ["train", "test"] as const;
const ALL = "all";

type Split = (typeof SPLITS)[number];
type PreflightStatus = keyof typeof AGENT_VERSIONS_COPY.preflight;
type AgentVersion = {
  id: string;
  label?: string | null;
  name?: string | null;
  isDefault?: boolean;
  preflightStatus?: string | null;
};

// Why an agent version isn't offered: its check failed or still runs, else it can't be run yet.
const whyNotOffered = (version: AgentVersion) =>
  ["failed", "pending"].includes(version.preflightStatus as PreflightStatus)
    ? AGENT_VERSIONS_COPY.preflight[version.preflightStatus as PreflightStatus]
    : RUN_PLAN_COPY.cantRunYet;

const optionLabel = (version: AgentVersion) =>
  version.isDefault ? `${named(version)} (${COPY.default})` : named(version);

// Versions are named after their change, so a name can outrun the drawer: cut it, the full name on hover.
const CutName = ({ name }: { name: string }) => (
  <OverflowTooltip title={name}>
    <Typography
      noWrap
      component="span"
      sx={{ display: "block", minWidth: 0, typography: "inherit" }}
    >
      {name}
    </Typography>
  </OverflowTooltip>
);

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
}: {
  piece: "agent" | "environment" | "suite";
  // The agent the environment tests, named beside the agent picker.
  agentName?: string;
  value?: string | null;
  options: AgentVersion[];
  // Agent versions a run can't take yet: listed greyed, with why, so none looks missing.
  unoffered?: AgentVersion[];
  disabled?: boolean;
  // A refusal that names this picker.
  errorText?: string | null;
  onChange: (id: string) => void;
}) {
  const field = useRef<HTMLDivElement>(null);
  // The open list is as wide as the field, so it stays inside the drawer.
  const [listWidth, setListWidth] = useState<number>();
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
          ref={field}
          select
          size="small"
          value={value || ""}
          onChange={(e) => onChange(e.target.value)}
          disabled={!options.length || disabled}
          SelectProps={{
            labelId: `run-pick-${piece}-label`,
            displayEmpty: true,
            onOpen: () => setListWidth(field.current?.offsetWidth),
            MenuProps: { PaperProps: { sx: { maxWidth: listWidth } } },
            renderValue: (id) => {
              const version = options.find((one) => one.id === id);
              return version ? (
                <CutName name={optionLabel(version)} />
              ) : (
                COPY.none
              );
            },
          }}
          error={Boolean(errorText)}
          helperText={errorText || undefined}
          sx={PICKER_SX}
        >
          {options.map((version) => (
            <MenuItem key={version.id} value={version.id}>
              <CutName name={optionLabel(version)} />
            </MenuItem>
          ))}
          {unoffered.map((version) => (
            <MenuItem key={version.id} value={version.id} disabled>
              <CutName name={`${named(version)} · ${whyNotOffered(version)}`} />
            </MenuItem>
          ))}
        </TextField>
      </Stack>
    </PlanRow>
  );
}

/** The locked pair's split: all scenarios, or its train or test split. */
export function SplitRow({
  lockedVersion,
  value,
  line,
  testOnly = false,
  disabled,
  onChange,
}: {
  // The locked version's scenario count in each split.
  lockedVersion: Partial<Record<Split, number>>;
  value?: string | null;
  // Under the picker: the whole split's lock and count.
  line?: ReactNode;
  // A test-only benchmark release offers no train split.
  testOnly?: boolean;
  disabled?: boolean;
  // (split or null for all scenarios)
  onChange: (split: string | null) => void;
}) {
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
        {SPLITS.filter((one) => !testOnly || one !== "train").map((one) => (
          <MenuItem key={one} value={one}>
            {COPY.split.option(one, lockedVersion[one])}
          </MenuItem>
        ))}
      </TextField>
    </PlanRow>
  );
}

/**
 * Trials per scenario, with the conversations they make beside it. What is typed stays while it is typed; a value
 * that isn't a whole number from 1 to 20 shows its error and is not passed on.
 */
export function TrialsRow({
  trials,
  scenarioCount,
  disabled,
  onChange,
  onProblem,
  detail,
}: {
  trials: number;
  scenarioCount?: number | null;
  disabled?: boolean;
  // Under the field: why the trials can't change.
  detail?: ReactNode;
  // (n) when trials change to a valid number; without it the field is read only.
  onChange?: (trials: number) => void;
  // (error text or null) as the typed value turns invalid or valid again.
  onProblem?: (problem: string | null) => void;
}) {
  const [text, setText] = useState(String(trials));
  const problem = trialsProblem(text);
  // A change from outside (a re-run's trials) replaces a valid entry.
  useEffect(() => {
    if (!trialsProblem(text) && Number(text) !== trials)
      setText(String(trials));
    // eslint-disable-next-line react-hooks/exhaustive-deps -- only an outside change of trials resets the text
  }, [trials]);
  useEffect(() => onProblem?.(problem), [problem, onProblem]);
  return (
    <PlanRow
      label={RUN_PLAN_COPY.trialsLabel}
      htmlFor="run-trials"
      detail={detail}
    >
      <Stack direction="row" spacing={1} alignItems="flex-start" minWidth={0}>
        <TextField
          id="run-trials"
          type="number"
          size="small"
          value={text}
          onChange={(e) => {
            setText(e.target.value);
            if (!trialsProblem(e.target.value))
              onChange?.(Number(e.target.value));
          }}
          disabled={!onChange || disabled}
          error={Boolean(problem)}
          helperText={problem || undefined}
          inputProps={{ min: MIN_TRIALS, max: MAX_TRIALS, step: 1 }}
          sx={{
            width: 72,
            "& .MuiInputBase-root": { typography: "s1" },
            "& .MuiInputBase-input": { py: 0.5, textAlign: "right" },
            "& .MuiFormHelperText-root": { mx: 0, whiteSpace: "nowrap" },
          }}
        />
        {scenarioCount != null && !problem && (
          <Typography
            noWrap
            sx={{
              typography: "s1",
              color: "text.secondary",
              lineHeight: "27px",
            }}
          >
            {RUN_PLAN_COPY.trialsTotal(scenarioCount, trials)}
          </Typography>
        )}
      </Stack>
    </PlanRow>
  );
}
