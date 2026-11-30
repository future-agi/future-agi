import PropTypes from "prop-types";
import { Typography } from "@mui/material";
import CustomTooltip from "src/components/tooltip";
import { useActors } from "src/api/simulate-environments/versions";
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
export default function PlanFactRows({ env, evaluations = [] }) {
  const evalNames = evaluations.map((one) => one.name).filter(Boolean);
  const limits = COPY.limits(env?.endConditions, env?.surface === "voice");

  return (
    <>
      {evalNames.length > 0 && (
        <PlanRow label={COPY.evaluationsLabel}>
          <OneLine text={evalNames.join(", ")} />
        </PlanRow>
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
  // The environment's selected evaluations.
  evaluations: PropTypes.arrayOf(PropTypes.shape({ name: PropTypes.string })),
};
