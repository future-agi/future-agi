import PropTypes from "prop-types";
import { useMemo, useState } from "react";
import { Stack, Typography } from "@mui/material";
import { rlOpenOf, splitsOf } from "../_mock/catalogue";
import { previousRunOf } from "../_mock/rlRuns";
import RlAfterLock from "../workspace/rl/RlAfterLock";
import RlCompareView from "../workspace/rl/RlCompareView";
import RlRunView from "../workspace/rl/RlRunView";
import useRlRuns from "../workspace/rl/useRlRuns";

/*
  RL access from the catalogue (rl.md step 1: Catalogue → environment → RL
  access). A launch world ships as a locked release with train and test
  splits, so a trainer can start from here without adopting it first. It is
  the same panel as an environment's RL access tab — ways in, endpoint, key,
  cost, command, training runs and the test split — on a read-only lock built
  from the catalogue's release. Train only: the test split is scored as a
  normal run, and its answers and hidden checks stay hidden.
*/

/* "2026.10.1" locked on 1 Oct 2026: a ready release was locked when it shipped. */
const lockedAtOf = (version) => {
  const [y, m] = String(version).split(".").map(Number);
  return new Date(Date.UTC(y || 2026, (m || 1) - 1, 1, 9)).toISOString();
};

/* The world as an environment the RL panel can read, and its lock. */
const worldEnvOf = (world, codeId) => ({
  id: codeId,
  name: world.name,
  /* A browser world reads as a browser environment: page or screen steps. */
  surface: world.template?.surface === "browser" ? "browser" : "chat",
  templateId: world.template?.id,
  tools: world.template?.tools || [],
});
const worldStateOf = (entry, codeId, n, own) => {
  const sp = splitsOf(entry, n);
  const ids = (count, tag) =>
    Array.from({ length: count || 0 }, (_, i) => `${codeId}-${tag}${i + 1}`);
  const train = ids(sp.train, "t");
  const test = ids(sp.test, "x");
  return {
    scenarios: [...train, ...test].map((id, i) => ({
      id,
      title: `Task ${i + 1}`,
      /* A ready release has no simulated actors that a trainer must answer. */
      subActors: [],
    })),
    lockedRelease: {
      version: entry.release.version,
      at: lockedAtOf(entry.release.version),
      splits: { train, test },
      rewardVersion: "v1",
    },
    ...own,
  };
};

export default function WorldRlAccess({ world }) {
  const entry = world.entry;
  const n = world.scenarios || 40;
  const ready = rlOpenOf(entry, n);
  const host = entry?.host || null;
  /* Keys, test runs and the tool format a trainer sets here; the lock is the release's. */
  const [own, setOwn] = useState({});
  const codeId = entry?.templateId || entry?.id || world.id;
  const env = useMemo(() => worldEnvOf(world, codeId), [world, codeId]);
  const envState = useMemo(
    () => (ready ? worldStateOf(entry, codeId, n, own) : null),
    [ready, entry, codeId, n, own],
  );
  const runs = useRlRuns(env, envState);
  /* A run or a comparison opens in place, like the tab's ?rlRun= and ?rlCompare=. */
  const [view, setView] = useState({ run: null, compare: null });
  const patch = (p) => setOwn((prev) => ({ ...prev, ...p }));
  const back = () => setView({ run: null, compare: null });
  const find = (id) => runs.find((r) => r.id === id) || null;

  if (!ready)
    return (
      <Typography sx={{ typography: "s2", color: "text.secondary" }}>
        {entry?.release?.testOnly
          ? "Test only · no training · no RL endpoint"
          : host
            ? `On ${host.name} only · the RL endpoint needs a tested adapter and train/test splits`
            : "The RL endpoint opens once this world passes its release checks and ships as a locked release with train and test splits."}
      </Typography>
    );

  const a = find(view.compare?.[0]);
  const b = a ? previousRunOf(runs, a) : null;
  const compareWith = find(view.compare?.[1]);
  if (a && (b || compareWith))
    return (
      <RlCompareView
        a={a}
        b={compareWith?.way === a.way ? compareWith : b}
        runs={runs}
        onBack={back}
        onPick={(x, y) => setView({ run: null, compare: [x, y] })}
      />
    );
  if (find(view.run))
    return (
      <RlRunView
        env={env}
        envState={envState}
        run={find(view.run)}
        runs={runs}
        onBack={back}
        onCompare={(x, y) => setView({ run: null, compare: [x, y] })}
      />
    );

  return (
    <Stack spacing={2}>
      <Typography sx={{ typography: "s2", color: "text.secondary" }}>
        Train your own model on this world. We run the world, the simulated
        people and the reward; attempts use the same credits as simulations.
        {host
          ? ` Runs here through a tested adapter on ${host.name}; ${entry.scoring}. A scoring failure is a grading error, never 0.`
          : ""}
      </Typography>
      <RlAfterLock
        env={env}
        envState={envState}
        patch={patch}
        runs={runs}
        onOpenRun={(id) => setView({ run: id, compare: null })}
        lockControls={false}
      />
    </Stack>
  );
}
WorldRlAccess.propTypes = { world: PropTypes.object.isRequired };
