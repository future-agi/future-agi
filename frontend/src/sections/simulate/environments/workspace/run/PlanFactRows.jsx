import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Button,
  ButtonBase,
  Chip,
  Collapse,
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

function InfoTip({ title }) {
  return (
    <Tooltip arrow title={title}>
      <Box
        component="span"
        aria-label={title}
        sx={{ display: "inline-flex", flexShrink: 0 }}
      >
        <Iconify
          icon="solar:info-circle-linear"
          width={14}
          sx={{ color: "text.disabled" }}
        />
      </Box>
    </Tooltip>
  );
}
InfoTip.propTypes = { title: PropTypes.string.isRequired };

// One evaluation as a tag; a long name is cut, whole on hover.
function EvalTag({ label }) {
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
EvalTag.propTypes = { label: PropTypes.string.isRequired };

// The environment's evaluations as tags, and Add: the Evaluations tab's own picker opens over the plan, which keeps
// its picks underneath and shows the new evaluation once the picker saves it.
function EvaluationsRow({ env, evaluations }) {
  const { canEdit } = useSimulationAccess();
  const [adding, setAdding] = useState(false);
  const names = evaluations.map((one) => one.name).filter(Boolean);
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
EvaluationsRow.propTypes = {
  env: PropTypes.object.isRequired,
  evaluations: PropTypes.arrayOf(PropTypes.shape({ name: PropTypes.string }))
    .isRequired,
};

// The agent and the workers its source declares; the full list (each worker's tools) is on the Contract tab.
function ParticipantsRow({ agentName, workers, onView }) {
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
ParticipantsRow.propTypes = {
  agentName: PropTypes.string,
  workers: PropTypes.arrayOf(
    PropTypes.shape({ id: PropTypes.string, display_name: PropTypes.string }),
  ).isRequired,
  onView: PropTypes.func,
};

// One line of the limits editor: what it is, a note under it, its value or field on the right.
function LimitLine({ label, detail, children }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      gap={2}
      sx={{
        py: 0.75,
        borderBottom: "1px solid",
        borderColor: "divider",
        "&:last-of-type": { borderBottom: 0 },
      }}
    >
      <Box sx={{ minWidth: 0, flex: 1 }}>
        <Typography noWrap sx={{ typography: "s2" }}>
          {label}
        </Typography>
        {detail && (
          <Typography noWrap sx={{ typography: "s3", color: "text.tertiary" }}>
            {detail}
          </Typography>
        )}
      </Box>
      <Box sx={{ flexShrink: 0, typography: "s1", color: "text.secondary" }}>
        {children}
      </Box>
    </Stack>
  );
}
LimitLine.propTypes = {
  label: PropTypes.string.isRequired,
  detail: PropTypes.string,
  children: PropTypes.node,
};

// The limits that end a trial, and the seed: the pencil opens them; only the seed is set per run.
function LimitsRow({ env, seed }) {
  const [editing, setEditing] = useState(false);
  const open = editing || Boolean(seed?.error);
  const voice = env?.surface === "voice";
  const end = env?.endConditions;
  const summary = COPY.limits(end, voice);
  const time = COPY.limitTime(end?.max_duration_seconds);
  return (
    <PlanRow
      label={COPY.limitsLabel}
      action={
        seed && (
          <Tooltip arrow title={open ? COPY.done : COPY.editLimits}>
            <span>
              <IconButton
                size="small"
                onClick={() => setEditing((shown) => !shown)}
                disabled={Boolean(seed.error)}
                aria-label={open ? COPY.done : COPY.editLimits}
                aria-expanded={open}
              >
                <Iconify
                  icon={open ? "solar:check-circle-linear" : "solar:pen-linear"}
                  width={16}
                />
              </IconButton>
            </span>
          </Tooltip>
        )
      }
      detail={
        seed && (
          <Collapse in={open}>
            <Box sx={{ pt: 0.5, pb: 1 }}>
              <LimitLine label={COPY.seedLabel} detail={COPY.seedDetail}>
                <TextField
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
                    "aria-label": COPY.seedLabel,
                    "aria-describedby": seed.error
                      ? "run-seed-error"
                      : undefined,
                    "data-testid": "run-seed",
                  }}
                  sx={{
                    // Wide enough for a 19-digit seed.
                    width: 184,
                    "& .MuiInputBase-root": { typography: "s1" },
                    "& .MuiInputBase-input": { py: 0.5 },
                  }}
                />
              </LimitLine>
              {seed.error && (
                <Typography
                  id="run-seed-error"
                  role="alert"
                  sx={{ typography: "s3", color: "error.main", pb: 0.75 }}
                >
                  {seed.error}
                </Typography>
              )}
              {time && (
                <LimitLine
                  label={voice ? COPY.longestCall : COPY.perTrial}
                  detail={COPY.fromContract}
                >
                  {time}
                </LimitLine>
              )}
              {end?.max_turns ? (
                <LimitLine label={COPY.turnLimit} detail={COPY.fromContract}>
                  {COPY.turns(end.max_turns)}
                </LimitLine>
              ) : null}
            </Box>
          </Collapse>
        )
      }
    >
      <Typography noWrap sx={{ typography: "s1" }} data-testid="run-limits">
        {summary || (
          <Box component="span" sx={{ color: "text.tertiary" }}>
            {COPY.noLimits}
          </Box>
        )}
        {seed?.value && (
          <Box component="span" sx={{ color: "text.tertiary" }}>
            {` · ${COPY.seedIs(seed.value)}`}
          </Box>
        )}
      </Typography>
    </PlanRow>
  );
}
LimitsRow.propTypes = {
  env: PropTypes.object,
  seed: PropTypes.shape({
    seed: PropTypes.string.isRequired,
    value: PropTypes.string,
    error: PropTypes.string,
    onChange: PropTypes.func.isRequired,
  }),
};

/**
 * What a run takes from the environment: its evaluations (more can be added), the agent's workers, and the limits
 * that end a call with the run's seed. A row with nothing to say is left out.
 */
export default function PlanFactRows({
  env,
  evaluations,
  seed,
  onViewWorkers,
}) {
  const workers = env?.workers || [];
  const limits = COPY.limits(env?.endConditions, env?.surface === "voice");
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
      {(limits || seed) && <LimitsRow env={env} seed={seed} />}
    </>
  );
}

PlanFactRows.propTypes = {
  env: PropTypes.shape({
    id: PropTypes.string,
    surface: PropTypes.string,
    testSubject: PropTypes.shape({ name: PropTypes.string }),
    // The workers the agent's source declares.
    workers: PropTypes.arrayOf(PropTypes.object),
    endConditions: PropTypes.shape({
      max_turns: PropTypes.number,
      max_duration_seconds: PropTypes.number,
    }),
  }),
  // The environment's selected evaluations; the row shows only when they are given.
  evaluations: PropTypes.arrayOf(PropTypes.shape({ name: PropTypes.string })),
  // The run's seed: typed text, the value sent (null for a new one), the server's refusal and the setter.
  seed: PropTypes.shape({
    seed: PropTypes.string.isRequired,
    value: PropTypes.string,
    error: PropTypes.string,
    onChange: PropTypes.func.isRequired,
  }),
  // Opens where the workers are listed in full; absent where that can't open.
  onViewWorkers: PropTypes.func,
};
