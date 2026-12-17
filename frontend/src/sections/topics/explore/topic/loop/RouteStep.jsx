import React from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import { Typography } from "@mui/material";
import { paths } from "src/routes/paths";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { metric } from "../../exploreModel";
import ConfirmStepDrawer from "../ConfirmStepDrawer";
import { LoopStep } from "./LoopParts";
import { CompareBars } from "./LoopVisuals";

// Step 1 on a well-served, high-volume request (topic.js:469-487): the
// cheapest model already serving the topic as well, and what routing the
// topic to it would save. The numbers are the topic's own: its cost a unit
// now, and the cheaper model's on the units it already served. Routing is
// set in Gateway, so the step opens Gateway's routing rather than saving a
// rule here.

export default function RouteStep({
  n,
  projectId,
  topic,
  units,
  route,
  open,
  onOpen,
  onClose,
  flash = false,
}) {
  const navigate = useNavigate();
  const saving = Math.round(route.saving * 100);
  const confirm = () => {
    onClose();
    navigate(paths.dashboard.gateway.settings);
  };
  return (
    <>
      <LoopStep
        n={n}
        title="Cheaper model"
        meta={`−${saving}% cost`}
        tip={`Already ${metric(route.resolution, "pct")} resolved. ${route.model} already serves it as well for about ${saving}% less. Routing is set in Gateway.`}
        onClick={onOpen}
        flash={flash}
      />
      {open && (
        <ConfirmStepDrawer
          open
          onClose={onClose}
          title="Route to a cheaper model"
          subtitle={topic.name}
          projectId={projectId}
          visual={
            <CompareBars
              label={`Cost per ${units.one}`}
              unit="usd"
              rows={[
                { label: "Now", value: route.cost, tone: "plain" },
                { label: "Routed", value: route.routed_cost, tone: "good" },
              ]}
            />
          }
          rows={[
            { label: "Applies to", value: topic.name },
            { label: "Sends to", value: route.model },
            {
              label: "Saves",
              value: `~${saving}% · ${metric(route.routed_cost, "usd")} vs ${metric(route.cost, "usd")} a ${units.one}`,
            },
            {
              label: "Tested",
              value: `${formatCount(route.model_units)} ${units.many} already on ${route.model}, ${metric(route.model_resolution, "pct")} resolved`,
            },
            {
              label: "Guard",
              value: `Resolution stays above ${metric(route.guard, "pct")} (step 4 watches it)`,
            },
          ]}
          confirmLabel="Open Gateway routing"
          confirmTip="Routing is set in Gateway settings. Nothing changes until you save it there."
          onConfirm={confirm}
        >
          <Typography variant="s1" color="text.secondary">
            Nothing changes here. Set the route for this topic&apos;s traffic
            in Gateway, then watch resolution after release.
          </Typography>
        </ConfirmStepDrawer>
      )}
    </>
  );
}

RouteStep.propTypes = {
  n: PropTypes.number.isRequired,
  projectId: PropTypes.string.isRequired,
  topic: PropTypes.object.isRequired,
  units: PropTypes.object.isRequired,
  route: PropTypes.shape({
    model: PropTypes.string.isRequired,
    cost: PropTypes.number.isRequired,
    routed_cost: PropTypes.number.isRequired,
    saving: PropTypes.number.isRequired,
    resolution: PropTypes.number,
    model_units: PropTypes.number,
    model_resolution: PropTypes.number,
    guard: PropTypes.number,
  }).isRequired,
  open: PropTypes.bool.isRequired,
  onOpen: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
  flash: PropTypes.bool,
};
