import PropTypes from "prop-types";
import { useNavigate, useSearchParams } from "react-router-dom";
import { Box } from "@mui/material";
import { paths } from "src/routes/paths";
import { previousRunOf } from "../../_mock/rlRuns";
import RlAfterLock from "./RlAfterLock";
import RlBeforeLock from "./RlBeforeLock";
import RlCompareView from "./RlCompareView";
import RlRunView from "./RlRunView";
import useRlRuns from "./useRlRuns";

/*
  The RL access tab: how RL works here and how to get ready before the lock;
  connect and the training runs after it. A run (?rlRun=) and a comparison
  (?rlCompare=a,b) open inside the tab, so a link lands on them.
*/
export default function RlAccessTab({ env, envState, patch, onGo }) {
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const locked = envState?.lockedRelease || null;
  const runs = useRlRuns(env, envState);
  const setQuery = (changes) =>
    setParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        Object.entries(changes).forEach(([k, v]) =>
          v == null ? next.delete(k) : next.set(k, v),
        );
        return next;
      },
      { replace: false },
    );
  const toScenarios = (split) =>
    navigate(
      `${paths.dashboard.simulate.environmentStep(env.id, "scenarios")}?split=${split}`,
    );

  const runId = params.get("rlRun");
  const [cmpA, cmpB] = (params.get("rlCompare") || "").split(",");
  const find = (id) => runs.find((r) => r.id === id) || null;
  const back = () => setQuery({ rlRun: null, rlCompare: null });

  let body;
  if (!locked) {
    body = (
      <RlBeforeLock
        env={env}
        envState={envState}
        patch={patch}
        onGo={onGo}
        onReviewSplit={() => toScenarios("all")}
      />
    );
  } else if (find(cmpA)) {
    const a = find(cmpA);
    /* Only a run of the same way in is compared. */
    const other = find(cmpB);
    const b = other?.way === a.way ? other : previousRunOf(runs, a);
    body = b ? (
      <RlCompareView
        a={a}
        b={b}
        runs={runs}
        onBack={back}
        onPick={(x, y) => setQuery({ rlCompare: `${x},${y}`, rlRun: null })}
      />
    ) : null;
  } else if (find(runId)) {
    body = (
      <RlRunView
        env={env}
        envState={envState}
        run={find(runId)}
        runs={runs}
        onBack={back}
        onCompare={(x, y) => setQuery({ rlCompare: `${x},${y}`, rlRun: null })}
      />
    );
  }
  if (locked && !body) {
    body = (
      <RlAfterLock
        env={env}
        envState={envState}
        patch={patch}
        runs={runs}
        onOpenRun={(id) => setQuery({ rlRun: id })}
        onRunTest={() => toScenarios("test")}
        onGo={onGo}
      />
    );
  }
  return <Box sx={{ p: 2 }}>{body}</Box>;
}
RlAccessTab.propTypes = {
  env: PropTypes.object.isRequired,
  envState: PropTypes.object.isRequired,
  /* Null for a read-only viewer: no buttons that change anything. */
  patch: PropTypes.func,
  onGo: PropTypes.func.isRequired,
};
