import { useState } from "react";
import {
  Button,
  ButtonBase,
  Chip,
  IconButton,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import AddEvaluationDrawer from "../evals/AddEvaluationDrawer";
import { RUN_PLAN_COPY as COPY } from "./readiness/readiness.constants";
import PlanRow from "./PlanRow";

const MUTED_SX = { typography: "s1", color: "text.tertiary" };

type Evaluation = { name?: string };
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
          width={14}
          sx={{ color: "text.disabled" }}
        />
      </IconButton>
    </Tooltip>
  );
}

// One evaluation as a tag; a long name is cut, whole on hover.
function EvalTag({ label }: { label: string }) {
  return (
    <Tooltip arrow title={label}>
      <Chip
        size="small"
        label={label}
        sx={{
          maxWidth: 240,
          bgcolor: "action.selected",
          color: "text.secondary",
          "& .MuiChip-label": { px: 0.75 },
        }}
      />
    </Tooltip>
  );
}

// The environment's evaluations as tags, and Add: the Evaluations tab's own picker opens over the plan, which keeps
// its picks underneath and shows the new evaluation once the picker saves it.
function EvaluationsRow({
  env,
  evaluations,
}: {
  env: PlanEnv;
  evaluations: Evaluation[];
}) {
  const { canEdit } = useSimulationAccess();
  const [adding, setAdding] = useState(false);
  const names = evaluations.map((one) => one.name).filter(Boolean) as string[];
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
          {!names.length && (
            <Typography sx={MUTED_SX}>{COPY.noEvaluations}</Typography>
          )}
          {canEdit && (
            <Button
              size="small"
              color="inherit"
              onClick={() => setAdding(true)}
              startIcon={<Iconify icon="solar:add-circle-linear" width={14} />}
              sx={{
                px: 0.75,
                minWidth: 0,
                color: "text.secondary",
                "& .MuiButton-startIcon": { mr: 0.5, ml: 0 },
              }}
            >
              {COPY.addEvaluation}
            </Button>
          )}
          <InfoTip title={COPY.evaluationsTip} />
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
          <ButtonBase
            onClick={onView}
            sx={{
              typography: "s1",
              color: "text.secondary",
              "&:hover": { color: "text.primary" },
            }}
          >
            {COPY.viewWorkers}
          </ButtonBase>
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

// The run's seed: empty draws a new one; the same seed draws the same variations again.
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
  seed,
  onViewWorkers,
}: {
  env?: PlanEnv;
  // The environment's selected evaluations; the row shows only when they are given.
  evaluations?: Evaluation[];
  // The run's seed: typed text, the server's refusal and the setter.
  seed?: Seed;
  // Opens where the workers are listed in full; absent where that can't open.
  onViewWorkers?: () => void;
}) {
  const workers = env?.workers || [];
  return (
    <>
      {evaluations && env?.id && (
        <EvaluationsRow env={env} evaluations={evaluations} />
      )}
      {workers.length > 0 && (
        <ParticipantsRow
          agentName={env?.testSubject?.name}
          workers={workers}
          onView={onViewWorkers}
        />
      )}
      {seed && <SeedRow seed={seed} />}
    </>
  );
}
