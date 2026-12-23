import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";

import Section from "src/components/section";
import { RouterLink } from "src/routes/components";
import { buildObserveLink } from "src/sections/omega/shared/observeLinks";

import { deploymentPath } from "../lib/links";
import {
  TRACING,
  pendingTracingText,
  tracingStateOf,
} from "../lib/observeState";
import DeployIcon from "./DeployIcon";

/**
 * Where this deployment's traces land (EE `observe`, PX-OBSERVE-WIRE). EE asks
 * Future AGI for the deployment's own Observe project on every deploy and
 * shows it here once it is linked; the relay forwards the deployment's traces
 * to that project only. So the card shows exactly one of:
 *  - linked: one click to the deployment's traces in Observe (a real link,
 *    same tab, with the way back);
 *  - pending / failing: that traces do not reach Observe, and why. EE's
 *    `linkError.message` names what fixes it (most failures EE retries by
 *    itself; a link Future AGI holds in another workspace cannot move), so
 *    this card adds no promise of its own;
 *  - off: this server does not link deployments to Observe;
 *  - tracing turned off for this deployment (`enabled` false), with the way to
 *    the traces sent before.
 * A saved change counts from a later revision (`appliesFromRevision`). Until
 * that one is live the server does not say whether the present one is traced,
 * so the card says what is waiting and claims neither.
 * With no relay at all (`observe` is null) there is nothing to show.
 */
function observeHref(deployment, location = window.location) {
  const observe = deployment?.observe;
  if (!observe || observe.link !== "linked" || !observe.projectId) return null;
  return buildObserveLink({
    projectId: observe.projectId,
    deploymentId: deployment.id,
    deploymentName: deployment.name,
    returnTo: deploymentPath(deployment.id),
    location,
    window: "7d",
  });
}

const OFF = "Tracing is off for this deployment, so its runs send no traces.";

export default function ObserveCard({ deployment }) {
  const observe = deployment?.observe;
  if (!observe) return null;
  const pending = pendingTracingText(deployment);
  const isOff = !pending && tracingStateOf(deployment).state === TRACING.OFF;
  const href = observeHref(deployment);

  if (href) {
    const intro = isOff
      ? `${OFF} Those sent before are in its own Observe project,`
      : pending
        ? "Traces of this deployment go to its own Observe project,"
        : "Every run of this deployment lands in its own Observe project,";
    return (
      <Section
        variant="panel"
        title="Traces"
        data-testid="observe-card"
        actions={
          <Button
            component={RouterLink}
            href={href}
            variant="outlined"
            color="inherit"
            size="small"
            sx={{ flexShrink: 0 }}
            startIcon={<DeployIcon name="external" size={14} />}
            data-testid="open-in-observe"
          >
            Open in Observe
          </Button>
        }
      >
        <Typography
          typography="s2"
          color="text.secondary"
          sx={{ overflowWrap: "anywhere" }}
        >
          {intro}{" "}
          <Box component="span" sx={{ fontFamily: "monospace" }}>
            {observe.projectName}
          </Box>
          .
          {observe.alertsDeferred && !isOff
            ? " Its two default alerts start once your plan has room for them."
            : ""}
          {pending ? ` ${pending}` : ""}
        </Typography>
      </Section>
    );
  }

  const message = isOff
    ? OFF
    : observe.link === "off"
      ? "This server does not send deployment traces to Observe. An administrator maps this workspace to Future AGI Observe to turn it on."
      : observe.link === "failing"
        ? `Traces do not reach Observe: ${observe.linkError?.message || "the link to Observe failed."}`
        : "Linking this deployment to its own Observe project. Traces reach Observe once it is linked.";
  return (
    <Section variant="panel" title="Traces" data-testid="observe-card">
      <Typography
        typography="s2"
        color={
          observe.link === "failing" && !isOff
            ? "status.warning.fg"
            : "text.secondary"
        }
        data-testid="observe-link-state"
        data-link={observe.link}
      >
        {message}
        {pending ? ` ${pending}` : ""}
      </Typography>
    </Section>
  );
}

ObserveCard.propTypes = { deployment: PropTypes.object.isRequired };
