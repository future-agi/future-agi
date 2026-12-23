import { useState, type SyntheticEvent } from "react";
import {
  Button,
  Chip,
  IconButton,
  MenuItem,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import { useAddSuggestedEvaluation } from "src/api/simulate-environments/environments";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import AddEvaluationDrawer from "../evals/AddEvaluationDrawer";
import { refusalText } from "../evals/refusalText";
import { RUN_PLAN_COPY as COPY } from "./readiness/readiness.constants";
import PlanRow from "./PlanRow";

const MUTED_SX = { typography: "s1", color: "text.tertiary" };

type Evaluation = { name?: string };
// One of `evaluations.suggested` on the environment detail: not added yet.
type SuggestedEvaluation = {
  name: string;
  description?: string;
  required?: boolean;
  pass_threshold?: number;
};
type PlanWorker = { id?: string; display_name?: string };
type PlanEnv = {
  id?: string;
  testSubject?: { name?: string };
  // The workers the agent's source declares.
  workers?: PlanWorker[];
};
type Seed = {
  seed: string;
  error?: string;
  onChange: (seed: string) => void;
};
type SavedPersonaOption = {
  id: string;
  name: string;
  languages?: string[];
};
type PersonaPicker = {
  value: string;
  options: SavedPersonaOption[];
  fallbackName?: string | null;
  disabled?: boolean;
  onChange: (personaId: string) => void;
};

// A button, so keyboard and touch reach the explanation too.
function InfoTip({ title, label }: { title: string; label?: string }) {
  return (
    <Tooltip arrow title={title}>
      <IconButton
        size="small"
        aria-label={label ?? title}
        sx={{ p: 0.25, flexShrink: 0 }}
      >
        <Iconify
          icon="solar:info-circle-linear"
          width={13}
          sx={{ color: "text.disabled" }}
        />
      </IconButton>
    </Tooltip>
  );
}

// One evaluation as a tag; a long name is cut, whole on hover. A suggested one is dashed with a +, one click to add.
function EvalTag({
  label,
  tip,
  suggested,
  disabled,
  onClick,
}: {
  label: string;
  tip?: string;
  suggested?: boolean;
  disabled?: boolean;
  onClick?: () => void;
}) {
  return (
    <Tooltip arrow title={tip ? `${label} · ${tip}` : label}>
      {/* A span, so the tip still shows while the tag is disabled. */}
      <span style={{ display: "inline-flex", minWidth: 0, maxWidth: "100%" }}>
        <Chip
          size="small"
          label={label}
          disabled={disabled}
          onClick={onClick}
          aria-label={suggested ? COPY.addSuggested(label) : undefined}
          variant={suggested ? "outlined" : "filled"}
          icon={
            suggested ? (
              <Iconify icon="solar:add-circle-linear" width={11} />
            ) : undefined
          }
          sx={{
            maxWidth: 240,
            color: "text.secondary",
            "& .MuiChip-label": { px: 0.75 },
            ...(suggested
              ? {
                  borderStyle: "dashed",
                  bgcolor: "transparent",
                  "& .MuiChip-icon": { ml: 0.75, mr: -0.25, color: "inherit" },
                }
              : { bgcolor: "action.selected" }),
          }}
        />
      </span>
    </Tooltip>
  );
}

type NamedSuggestion = SuggestedEvaluation & { name: string };

// The environment's evaluations as tags, its suggested ones as dashed tags, and Add: the Evaluations tab's own picker
// opens over the plan, which keeps its picks underneath and shows the new evaluation once the picker saves it. A
// suggested one is saved to the environment on click, as on the Evaluations tab.
function EvaluationsRow({
  env,
  evaluations,
  suggested,
}: {
  env: PlanEnv;
  evaluations: Evaluation[];
  suggested: SuggestedEvaluation[];
}) {
  const { canEdit } = useSimulationAccess();
  const [adding, setAdding] = useState(false);
  const addSuggested = useAddSuggestedEvaluation();
  const names = evaluations.map((one) => one.name).filter(Boolean) as string[];
  const offered = canEdit
    ? suggested.filter((one): one is NamedSuggestion =>
        Boolean(one.name && !names.includes(one.name)),
      )
    : [];
  const add = (one: NamedSuggestion) =>
    addSuggested
      .mutateAsync({
        id: env.id,
        name: one.name,
        required: Boolean(one.required),
        passThreshold: one.pass_threshold,
      })
      .catch((error: unknown) =>
        enqueueSnackbar(refusalText(error, COPY.addSuggestedFailed), {
          variant: "error",
        }),
      );
  return (
    <>
      <PlanRow label={COPY.evaluationsLabel}>
        <Stack
          direction="row"
          alignItems="center"
          flexWrap="wrap"
          gap={0.5}
          sx={{ minWidth: 0, py: 0.25 }}
          data-testid="run-evaluations"
        >
          {names.map((name) => (
            <EvalTag key={name} label={name} />
          ))}
          {offered.map((one) => (
            <EvalTag
              key={`suggested-${one.name}`}
              label={one.name}
              tip={COPY.suggestedTip(one.description)}
              suggested
              disabled={addSuggested.isPending}
              onClick={() => add(one)}
            />
          ))}
          {!names.length && !offered.length && (
            <Typography sx={MUTED_SX}>{COPY.noEvaluations}</Typography>
          )}
          {canEdit && (
            <Button
              variant="outlined"
              size="small"
              color="inherit"
              onClick={() => setAdding(true)}
              startIcon={<Iconify icon="solar:add-circle-linear" width={13} />}
              sx={{
                // No left padding, so a wrapped Add lines up with the tags' left edge.
                pl: 0,
                pr: 0.75,
                minWidth: 0,
                color: "text.secondary",
                "& .MuiButton-startIcon": { mr: 0.5, ml: 0 },
              }}
            >
              {COPY.addEvaluation}
            </Button>
          )}
          <InfoTip
            title={
              offered.length
                ? COPY.evaluationsSuggestedTip
                : COPY.evaluationsTip
            }
          />
        </Stack>
      </PlanRow>
      {adding && (
        <AddEvaluationDrawer open env={env} onClose={() => setAdding(false)} />
      )}
    </>
  );
}

// The agent and the workers its source declares; the full list (each worker's tools) is on the Contract tab.
function ParticipantsRow({
  agentName,
  workers,
  onView,
}: {
  agentName?: string;
  workers: PlanWorker[];
  onView?: () => void;
}) {
  const names = workers.map((one) => one.display_name || one.id);
  return (
    <PlanRow
      label={COPY.participantsLabel}
      action={
        onView ? (
          <Button
            variant="outlined"
            color="inherit"
            size="small"
            onClick={onView}
          >
            {COPY.viewWorkers}
          </Button>
        ) : null
      }
    >
      <Stack direction="row" alignItems="center" spacing={0.75} minWidth={0}>
        <Typography noWrap sx={{ typography: "s1", minWidth: 0 }}>
          {COPY.participants(agentName, names.length)}
        </Typography>
        <InfoTip title={names.join(", ")} />
      </Stack>
    </PlanRow>
  );
}

function PersonaRow({ persona }: { persona: PersonaPicker }) {
  const hasSelected =
    Boolean(persona.value) &&
    persona.options.some((opt) => opt.id === persona.value);
  // Where the list fits: under the field unless the space above is clearly bigger.
  const [menu, setMenu] = useState({ above: false, maxHeight: 320 });
  const placeMenu = (event: SyntheticEvent) => {
    const rect = (event.currentTarget as HTMLElement).getBoundingClientRect();
    const below = window.innerHeight - rect.bottom - 16;
    const above = rect.top - 16;
    const up = below < 160 && above > below;
    setMenu({ above: up, maxHeight: Math.min(320, up ? above : below) });
  };
  return (
    <PlanRow label="Persona" htmlFor="run-persona">
      <Stack direction="row" spacing={1} alignItems="center" minWidth={0}>
        <TextField
          id="run-persona"
          select
          size="small"
          value={persona.value}
          disabled={persona.disabled}
          onChange={(event) => persona.onChange(event.target.value)}
          SelectProps={{
            displayEmpty: true,
            onOpen: placeMenu,
            // Open the list beside the field instead of centring it over the select.
            MenuProps: {
              anchorOrigin: {
                vertical: menu.above ? "top" : "bottom",
                horizontal: "left",
              },
              transformOrigin: {
                vertical: menu.above ? "bottom" : "top",
                horizontal: "left",
              },
              PaperProps: {
                sx: { maxHeight: menu.maxHeight, mt: menu.above ? -0.5 : 0.5 },
              },
            },
          }}
          inputProps={{
            "aria-label": "Persona",
            "data-testid": "run-persona",
          }}
          sx={{
            minWidth: 220,
            maxWidth: 320,
            "& .MuiInputBase-root": { typography: "s1" },
            "& .MuiInputBase-input": { py: 0.5 },
          }}
        >
          <MenuItem value="">Scenario defaults</MenuItem>
          {persona.value && !hasSelected ? (
            <MenuItem value={persona.value}>
              {persona.fallbackName || "Selected persona"}
            </MenuItem>
          ) : null}
          {persona.options.map((opt) => {
            const langs = Array.isArray(opt.languages)
              ? opt.languages.filter(Boolean).join(", ")
              : "";
            return (
              <MenuItem key={opt.id} value={opt.id}>
                {langs ? `${opt.name} (${langs})` : opt.name}
              </MenuItem>
            );
          })}
        </TextField>
        <InfoTip title="Apply a saved persona matching this environment's channel to every call in the run." />
      </Stack>
    </PlanRow>
  );
}

// The run's seed: empty draws a new one; the same seed draws the same personas and variations again.
function SeedRow({ seed }: { seed: Seed }) {
  return (
    <PlanRow
      label={COPY.seedLabel}
      htmlFor="run-seed"
      detail={
        <Stack spacing={0.5} sx={{ pb: 0.5 }}>
          <Typography
            id="run-seed-helper"
            sx={{ typography: "s3", color: "text.tertiary" }}
          >
            {COPY.seedHelper}
          </Typography>
          {seed.error && (
            <Typography
              id="run-seed-error"
              role="alert"
              sx={{ typography: "s3", color: "error.main" }}
            >
              {seed.error}
            </Typography>
          )}
        </Stack>
      }
    >
      <Stack direction="row" spacing={1} alignItems="center" minWidth={0}>
        <TextField
          id="run-seed"
          size="small"
          value={seed.seed}
          placeholder={COPY.seedNew}
          // Only digits make a seed; its range is the server's to check.
          onChange={(event) =>
            seed.onChange(event.target.value.replace(/\D/g, ""))
          }
          error={Boolean(seed.error)}
          inputProps={{
            inputMode: "numeric",
            "aria-describedby": seed.error
              ? "run-seed-error"
              : "run-seed-helper",
            "data-testid": "run-seed",
          }}
          sx={{
            // Wide enough for a 19-digit seed.
            width: 184,
            "& .MuiInputBase-root": { typography: "s1" },
            "& .MuiInputBase-input": { py: 0.5 },
          }}
        />
        <InfoTip title={COPY.seedDetail} label={COPY.seedInfoLabel} />
      </Stack>
    </PlanRow>
  );
}

/**
 * What a run takes from the environment: its evaluations (more can be added) and the agent's workers, and the run's
 * seed. A row with nothing to say is left out.
 */
export default function PlanFactRows({
  env,
  evaluations,
  suggestedEvaluations,
  persona,
  seed,
  onViewWorkers,
}: {
  env?: PlanEnv;
  // The environment's selected evaluations; the row shows only when they are given.
  evaluations?: Evaluation[];
  // The environment's suggested evaluations not added yet, offered as dashed tags.
  suggestedEvaluations?: SuggestedEvaluation[];
  // Optional saved persona override matching the environment's channel.
  persona?: PersonaPicker;
  // The run's seed: typed text, the server's refusal and the setter.
  seed?: Seed;
  // Opens where the workers are listed in full; absent where that can't open.
  onViewWorkers?: () => void;
}) {
  const workers = env?.workers || [];
  return (
    <>
      {evaluations && env?.id && (
        <EvaluationsRow
          env={env}
          evaluations={evaluations}
          suggested={suggestedEvaluations || []}
        />
      )}
      {workers.length > 0 && (
        <ParticipantsRow
          agentName={env?.testSubject?.name}
          workers={workers}
          onView={onViewWorkers}
        />
      )}
      {persona && <PersonaRow persona={persona} />}
      {seed && <SeedRow seed={seed} />}
    </>
  );
}
