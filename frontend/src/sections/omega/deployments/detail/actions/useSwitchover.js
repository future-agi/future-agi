import { useRef, useState } from "react";

import { OMEGA_PART } from "src/sections/omega/shell/rollout";
import { switchoverSentence } from "src/sections/omega/shell/switches";
import { useOmegaPart } from "src/sections/omega/shell/useOmegaPart";

import { SWITCHOVER, switchoverOf } from "../../lib/switchover";

/**
 * The switch-over part of a Roll back or Redeploy question: what callers will
 * notice, and the choice to keep answering them where the server offers it.
 * The choice starts switched off: the second copy has its own data, so an
 * agent that saves its own must not get one because somebody only confirmed.
 *
 * `body` is what the request adds for it: nothing unless the choice is shown
 * and on. `pending`: a request is out. The server starts the second copy then
 * and stops offering one, so the question keeps what it said when it was sent.
 */
export function useSwitchover(deployment, revision, pending) {
  const noDowntime = useOmegaPart(OMEGA_PART.DEPLOY_NO_DOWNTIME);
  const [wanted, setWanted] = useState(false);
  const shown = useRef(null);
  if (!pending || !shown.current) shown.current = switchoverOf(deployment);
  const mode = shown.current;
  const offered = mode === SWITCHOVER.CHOICE;
  const keep = offered && wanted;

  let sentence;
  if (mode === SWITCHOVER.DOWN)
    sentence = `The agent answers calls again once revision ${revision} has started.`;
  else if (mode === SWITCHOVER.CONTINUOUS)
    sentence =
      "New conversations and runs keep getting answers: more than one copy is running, and they are replaced one at a time. Calls of LangGraph clients, A2A, MCP and your own routes wait while the first one is replaced.";
  else if (keep)
    sentence =
      revision === deployment.liveRevision
        ? "New conversations and runs keep getting answers while it starts."
        : `Revision ${deployment.liveRevision} keeps answering new conversations and runs until revision ${revision} is ready.`;
  // What the server says about this deployment counts more than the release.
  else
    sentence = switchoverSentence(
      noDowntime && deployment.rollbackContinuity !== "brief_interruption",
      revision,
    );

  return {
    offered,
    keep,
    sentence,
    setWanted,
    body: keep ? { keepTraffic: true } : {},
  };
}

export default useSwitchover;
