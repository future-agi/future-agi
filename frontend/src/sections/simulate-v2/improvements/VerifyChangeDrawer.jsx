import PropTypes from "prop-types";
import { useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  Box,
  Button,
  IconButton,
  Link,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import SideDrawer from "../components/SideDrawer";
import CodingAgentBriefDrawer from "../components/CodingAgentBriefDrawer";
import { useSimStore } from "../store";
import { runSummaries } from "../_mock/comparison";
import { agentSourceOf } from "../_mock/agentRegistry";
import { envVersionNameOf } from "../_mock/codeRefs";
import { resolveEval } from "../_mock/evals";
import { runScopeOf } from "../_mock/runScope";
import {
  FIX_DEFAULTS,
  baseRunOf,
  envMustPassOf,
  repeatsFor,
} from "../_mock/improvementStart";
import { estimateRunPlan, rangeLabel } from "../_mock/pricing";
import { optimizationId } from "../_mock/optimizationRuns";
import { agentVersions, currentAgentVersion } from "../_mock/versions";
import { startImproverSession } from "../_mock/integrations";
import { asCoderImprovement } from "../_mock/improverAttempts";
import { epochBriefOf } from "./epochBrief";
import { improvementPath } from "./improvementNav";

/* With no epoch to borrow its sets from, a check splits the baseline run's
   scenarios itself: the failing ones are what the change targets, some of
   the rest are held back, and the ones passing every time must keep passing. */
const resultFromRun = (run, lock = null) => {
  const tasks = run?.tasks || [];
  /* A locked release holds back exactly its test split. */
  const lockedTest = lock?.test?.length ? new Set(lock.test) : null;
  const share = (t) => t.passShare ?? (t.status === "passed" ? 1 : 0);
  const pool = lockedTest ? tasks.filter((t) => !lockedTest.has(t.id)) : tasks;
  const failing = pool.filter((t) => share(t) < 1);
  const passing = pool.filter((t) => share(t) >= 1);
  const visible = (failing.length ? failing : pool).slice(0, 8);
  const rest = pool.filter((t) => !visible.includes(t));
  const held = lockedTest
    ? tasks.filter((t) => lockedTest.has(t.id))
    : rest.slice(0, Math.min(8, Math.max(4, Math.round(rest.length / 4))));
  const mustPass = passing
    .filter((t) => !visible.includes(t) && !held.includes(t))
    .slice(0, 12);
  const heldBase = held.length
    ? Math.round((100 * held.filter((t) => share(t) >= 1).length) / held.length)
    : 0;
  return {
    trainMeasuredTasks: visible,
    heldTasks: held,
    mustPassTasks: mustPass.map((t) => ({ ...t, critical: true })),
    mustPassIds: mustPass.map((t) => t.id),
    trainMeasured: visible.length,
    heldMeasured: held.length,
    mustPassMeasured: mustPass.length,
    heldBase,
    repeats: run?.repeats || 1,
  };
};

const compactInputSx = {
  "& .MuiInputBase-root": { typography: "s2" },
};

/*
  Verify a change (Flow D). The user changed the agent — themselves or with
  their coding agent — and wants to know what it did. Pick the version and
  what to compare it with; the environment runs on it and the result page
  shows each scenario against that baseline, with held-back and must-pass,
  charged like a run. A coding agent sending versions is one way to start
  the same check: its submissions land as candidates on the same page.
*/
export default function VerifyChangeDrawer({ open, onClose, envId }) {
  const navigate = useNavigate();
  const { state, commit } = useSimStore();
  const env = (state.myEnvironments || []).find((e) => e.id === envId) || null;
  const es = state.byEnv?.[envId] || null;
  const [versionPick, setVersionPick] = useState("");
  const [basePick, setBasePick] = useState("");
  const [briefOpen, setBriefOpen] = useState(false);

  /* Newest first; the default is the newest version. */
  const versions = useMemo(
    () => (es ? [...agentVersions(es)].reverse() : []),
    [es],
  );
  const inUse = es ? currentAgentVersion(es)?.label : null;
  const version =
    versionPick ||
    versions[0]?.label ||
    "";
  const nameOf = (label) => envVersionNameOf(es, label, envId).main || label;

  /* Finished runs, newest first. The baseline defaults to the latest one on
     the version in use. */
  const runs = useMemo(
    () =>
      env && es
        ? runSummaries(env, es)
            .filter((r) => r.status !== "running" && r.status !== "queued")
            .reverse()
        : [],
    [env, es],
  );
  /* The baseline is the latest run on another version than the one checked. */
  const defaultBase =
    runs.find((r) => r.agentVersion && r.agentVersion !== version) ||
    (env && es ? baseRunOf(env, es, inUse) : null) ||
    runs[0] ||
    null;
  const baseId = basePick || defaultBase?.id || "";
  const base = runs.find((r) => r.id === baseId) || null;
  const runName = (r) => `Run ${r.ordinal}`;

  /* What runs: the environment's scenarios, plus held-back and must-pass. */
  const scenarios = env && es ? runScopeOf(env, es).count : 0;
  const mustPass = env && es ? envMustPassOf(env, es).gated.length : 0;
  /* Held back is read off the newest epoch here; a quarter of the set, at
     least four, when there is none. */
  const model = (es?.optimizations || []).find(
    (o) => o.result?.trainMeasuredTasks?.length,
  );
  const modelResult = model?.result || resultFromRun(base, es?.lockedRelease?.splits);
  const heldBack =
    modelResult.heldMeasured ??
    Math.min(8, Math.max(4, Math.round(scenarios / 4)));
  const whatRuns = `${scenarios} scenarios · ${heldBack} held back · ${mustPass} must-pass`;

  const estimate =
    env && es && version
      ? estimateRunPlan({
          env,
          envState: es,
          scenarios,
          attempts: repeatsFor(env, es),
          versions: [version],
          evals: (es.evals || []).map(resolveEval).filter(Boolean),
          runLocation: es.agent?.values?.runLocation || null,
        })
      : null;
  const cost = estimate
    ? rangeLabel(
        estimate.platform.low,
        estimate.platform.high,
        estimate.platform.unknown,
      )
    : "";
  const costLabel = cost ? `≈ ${cost}` : "";

  const canStart = !!version && !!base;

  const verify = () => {
    if (!canStart) return;
    const id = optimizationId(es);
    const checked = nameOf(version);
    const record = asCoderImprovement(
      {
        ...(model || { scenarioIds: [], budget: FIX_DEFAULTS.dollars }),
        id,
        result: modelResult,
        name: `Verify ${version} against ${runName(base)}`,
        kind: "verify",
        createdAt: new Date().toISOString(),
        trigger: { kind: "manual" },
        fromRunId: base.id,
        baseAgentVersion: base.agentVersion || inUse,
        closedAs: null,
        pendingResult: undefined,
        frozen: { ...(model.frozen || {}), staticCheck: 1 },
        verify: {
          version,
          versionLabel: checked,
          baseRunId: base.id,
          baseLabel: `${runName(base)} · ${base.agentVersion || inUse}`,
          whatRuns,
          costLabel,
        },
      },
      { id: null, label: "Your version" },
    );
    const deployed = ["endpoint", "framework"].includes(
      agentSourceOf(es.agent).kind,
    );
    startImproverSession({
      agentId: null,
      envId,
      optId: id,
      where: deployed ? "deployed" : "future-agi",
    });
    commit({
      type: "patchEnvState",
      envId,
      patch: { optimizations: [...(es.optimizations || []), record] },
    });
    onClose();
    navigate(improvementPath(envId, id));
  };

  if (!env || !es) return null;

  return (
    <>
      <SideDrawer open={open} onClose={onClose} width={480}>
        <Stack sx={{ height: "100%", minHeight: 0 }}>
          <Stack
            direction="row"
            alignItems="center"
            spacing={1}
            sx={{
              px: 2.5,
              pt: 2,
              pb: 1.5,
              flexShrink: 0,
              borderBottom: "1px solid",
              borderColor: "divider",
            }}
          >
            <Box sx={{ flex: 1, minWidth: 0 }}>
              <Typography sx={{ typography: "s1", fontWeight: 600 }}>
                Verify a change
              </Typography>
              <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                Run the environment on a new version and see each scenario
                against a baseline.
              </Typography>
            </Box>
            <IconButton size="small" aria-label="Close" onClick={onClose}>
              <Iconify icon="solar:close-linear" width={18} />
            </IconButton>
          </Stack>

          <Stack
            spacing={2.5}
            sx={{ px: 2.5, py: 2, flex: 1, overflowY: "auto" }}
          >
            <Box>
              <Typography sx={{ typography: "s2", fontWeight: 600, mb: 0.75 }}>
                Version to check
              </Typography>
              <TextField
                select
                fullWidth
                size="small"
                value={version}
                onChange={(e) => setVersionPick(e.target.value)}
                sx={compactInputSx}
              >
                {versions.map((v) => (
                  <MenuItem key={v.label} value={v.label}>
                    {nameOf(v.label)}
                    {v.label === inUse ? " · in use" : ""}
                  </MenuItem>
                ))}
              </TextField>
            </Box>

            <Box>
              <Typography sx={{ typography: "s2", fontWeight: 600, mb: 0.75 }}>
                Compared with
              </Typography>
              <TextField
                select
                fullWidth
                size="small"
                value={baseId}
                onChange={(e) => setBasePick(e.target.value)}
                disabled={!runs.length}
                helperText={
                  runs.length ? "" : "Run the environment once first."
                }
                sx={compactInputSx}
              >
                {runs.map((r) => (
                  <MenuItem key={r.id} value={r.id}>
                    {`${runName(r)} · ${r.agentVersion || ""}`}
                  </MenuItem>
                ))}
              </TextField>
            </Box>

            <Box
              sx={{
                border: "1px solid",
                borderColor: "divider",
                borderRadius: 1,
                "& > * + *": { borderTop: "1px solid", borderColor: "divider" },
              }}
            >
              {[
                ["What runs", whatRuns],
                [
                  "Cost",
                  `Charged like a run${costLabel ? ` · ${costLabel}` : ""}`,
                ],
              ].map(([k, v]) => (
                <Stack
                  key={k}
                  direction="row"
                  spacing={2}
                  sx={{ px: 1.5, py: 0.875 }}
                >
                  <Typography
                    sx={{ typography: "s2", color: "text.tertiary", width: 80 }}
                  >
                    {k}
                  </Typography>
                  <Typography sx={{ typography: "s2", flex: 1, minWidth: 0 }}>
                    {v}
                  </Typography>
                </Stack>
              ))}
            </Box>
          </Stack>

          <Stack
            spacing={1}
            sx={{
              px: 2.5,
              py: 2,
              flexShrink: 0,
              borderTop: "1px solid",
              borderColor: "divider",
            }}
          >
            <Button
              variant="contained"
              color="primary"
              disabled={!canStart}
              onClick={verify}
            >
              Verify
            </Button>
            <Typography
              sx={{
                typography: "s3",
                color: "text.secondary",
                textAlign: "center",
              }}
            >
              Or let your coding agent send versions:{" "}
              <Link
                component="button"
                type="button"
                underline="hover"
                onClick={() => setBriefOpen(true)}
                sx={{
                  typography: "s3",
                  fontWeight: 600,
                  color: "text.primary",
                }}
              >
                Copy brief
              </Link>
            </Typography>
          </Stack>
        </Stack>
      </SideDrawer>

      <CodingAgentBriefDrawer
        open={briefOpen}
        onClose={() => setBriefOpen(false)}
        title="Brief for your coding agent"
        subtitle="Paste this into your coding agent. It sends each version with submit_epoch_attempt."
        getText={() =>
          epochBriefOf({
            record: model || { id: "verify", name: "Verify a change" },
            env,
            envState: es,
            state,
            name: "Verify a change",
            title: `Verify a new version of ${es?.agent?.name || env?.name || "the agent"}`,
            start: false,
          })
        }
      />
    </>
  );
}

VerifyChangeDrawer.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func.isRequired,
  envId: PropTypes.string,
};
