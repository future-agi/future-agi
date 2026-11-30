import PropTypes from "prop-types";
import { useState } from "react";
import { Button, Typography } from "@mui/material";
import CustomTooltip from "src/components/tooltip";
import { useActors } from "src/api/simulate-environments/versions";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import AddEvaluationDrawer from "../evals/AddEvaluationDrawer";
import { RUN_PLAN_COPY as COPY } from "./readiness/readiness.constants";
import PlanRow from "./PlanRow";

// A value that can run long: one line, the whole of it on hover.
function OneLine({ text }) {
  return (
    <CustomTooltip show size="small" arrow title={text}>
      <Typography noWrap sx={{ typography: "s1" }}>
        {text}
      </Typography>
    </CustomTooltip>
  );
}
OneLine.propTypes = { text: PropTypes.string.isRequired };

// The environment's evaluations, and Add: the Evaluations tab's own picker opens over the plan, which keeps its picks
// underneath and shows the new evaluation once the picker saves it.
function EvaluationsRow({ env, evaluations }) {
  const { canEdit } = useSimulationAccess();
  const [adding, setAdding] = useState(false);
  const names = evaluations.map((one) => one.name).filter(Boolean);
  return (
    <>
      <PlanRow
        label={COPY.evaluationsLabel}
        action={
          canEdit && (
            <Button
              size="small"
              color="inherit"
              onClick={() => setAdding(true)}
              sx={{ py: 0, color: "text.secondary" }}
            >
              {COPY.addEvaluation}
            </Button>
          )
        }
      >
        {names.length > 0 ? (
          <OneLine text={names.join(", ")} />
        ) : (
          <Typography sx={{ typography: "s1", color: "text.secondary" }}>
            {COPY.noEvaluations}
          </Typography>
        )}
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

// The actors that take part; asked for only where the environment shows actors.
function ParticipantsRow({ envId }) {
  const cast = useActors(envId).data?.actors || [];
  if (!cast.length) return null;
  return (
    <PlanRow label={COPY.participantsLabel}>
      <OneLine
        text={cast
          .map((one) => one.name)
          .filter(Boolean)
          .join(", ")}
      />
    </PlanRow>
  );
}
ParticipantsRow.propTypes = { envId: PropTypes.string.isRequired };

/**
 * What a run takes from the environment as it is, read only: its evaluations, the actors that take part and the
 * limits that end a call. A row with nothing to say is left out.
 */
export default function PlanFactRows({ env, evaluations }) {
  const limits = COPY.limits(env?.endConditions, env?.surface === "voice");

  return (
    <>
      {evaluations && env?.id && (
        <EvaluationsRow env={env} evaluations={evaluations} />
      )}
      {env?.id && env.actorsTab && <ParticipantsRow envId={env.id} />}
      {limits && (
        <PlanRow label={COPY.limitsLabel}>
          <Typography sx={{ typography: "s1" }}>{limits}</Typography>
        </PlanRow>
      )}
    </>
  );
}

PlanFactRows.propTypes = {
  env: PropTypes.shape({
    id: PropTypes.string,
    surface: PropTypes.string,
    // Set where the environment shows actors.
    actorsTab: PropTypes.string,
    endConditions: PropTypes.shape({
      max_turns: PropTypes.number,
      max_duration_seconds: PropTypes.number,
    }),
  }),
  // The environment's selected evaluations; the row shows only when they are given.
  evaluations: PropTypes.arrayOf(PropTypes.shape({ name: PropTypes.string })),
};
