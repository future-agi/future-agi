import PropTypes from "prop-types";
import { useEffect, useMemo, useState } from "react";
import {
  Box,
  Button,
  IconButton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import StatusBadge from "src/components/status-badge/StatusBadge";
import Iconify from "src/components/iconify";
import SideDrawer from "../../components/SideDrawer";
import EpochCandidatesTable from "../../improvements/EpochCandidatesTable";
import {
  ATTEMPT_BUDGET,
  TIERS,
  attemptProof,
  attemptsOf,
  sessionState,
} from "../../_mock/improverAttempts";
import {
  codingAgentById,
  heldBackHiddenFrom,
  openPr,
  useIntegrations,
} from "../../_mock/integrations";
import { prOfImprovement } from "../../_mock/improvementPr";
import { definitionOf } from "../../_mock/agentRegistry";
import { candidateRouteOf } from "../../_mock/candidateRoute";
import { creditsForUsd, creditsLabel } from "../../_mock/metering";
import { improvementTotalSpend } from "../../_mock/optimizationRuns";
import { scenarioTitle } from "../../_mock/scenarios";

const MONO = "ui-monospace, Menlo, monospace";
const OUTCOME = {
  fixed: "Fixed",
  broke: "Broke",
  same: "Unchanged",
  "still-failing": "Still failing",
  flaky: "Flaky",
  "not-run": "Not run",
};

/**
 * The customer's coding agent, working on this improvement: each submission
 * as a trial labelled with its improver, judged the same way as ours. The
 * agent proposes; only Future AGI marks a candidate proven.
 *
 * Shows the attempts so far, what each cost against the improvement's
 * budget, where it ran, the verdict the agent was sent — per-scenario
 * results for the visible scenarios, pass or fail only for must-pass — and,
 * once one passes, the proof it carries into its PR.
 */
export default function ImproverAttempts({
  record,
  env,
  envState,
  session,
  name,
  searchSpent,
}) {
  const [now, setNow] = useState(Date.now());
  const [open, setOpen] = useState(null);
  const budgetLeft = (record.budget || Infinity) - (searchSpent || 0);
  /* Where its candidates can run follows how the agent came in. */
  const tier = candidateRouteOf(envState?.agent).tier;
  const attempts = useMemo(
    () =>
      attemptsOf(record, session, {
        now,
        surface: env?.surface,
        budgetLeft,
        tier,
      }),
    [record, session, now, env, budgetLeft, tier],
  );
  const status = sessionState(session, attempts);
  const { prs } = useIntegrations();

  /* Submissions arrive while the agent works — tick until it's done. */
  useEffect(() => {
    if (status?.key !== "waiting") return undefined;
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, [status?.key]);

  /* A passing verdict: the agent opens its PR with our proof — when the
     agent's code lives in a repository it can push to. */
  const accepted = status?.key === "accepted" ? status.attempt : null;
  const def = definitionOf(envState?.agent);
  const repo =
    (def.kind === "repo" || def.kind === "framework") && def.repoUrl
      ? (def.repoUrl || "").replace(/^https?:\/\/github\.com\//, "")
      : null;
  const pr = prOfImprovement(
    (prs || []).filter((p) => p.by === accepted?.improver),
    record.id,
    env?.id,
  );
  useEffect(() => {
    if (!accepted || !repo || pr || record.kind === "verify") return;
    openPr({
      repo,
      title: `Fix: ${accepted.title}`,
      files: [{ path: "agent", title: accepted.title }],
      handoffKey: record.id,
      /* Improvement ids repeat across environments — the PR names its own. */
      envId: env?.id,
      envName: env?.name,
      by: accepted.improver,
      body: attemptProof(record, accepted, name),
      /* The verify check re-runs everything on the PR's commit — visible,
         held-back and must-pass, not just what the agent could see. */
      check: {
        scenarios:
          accepted.visible.length +
          accepted.mustPass.total +
          (record.result?.heldMeasured || 0),
        /* Today's agent and the accepted attempt, on the visible scenarios. */
        before: accepted.before,
        after: accepted.score,
      },
    });
  }, [accepted, repo, pr, record, name, env?.id, env?.name]);

  if (!session) return null;
  /* Everything the epoch spent — reproducing, the search and these
     candidates — the same figure the Epochs list shows. */
  const total = improvementTotalSpend(record, env?.surface, { attempts });
  const improver =
    codingAgentById(session.agentId)?.label ||
    (record.kind === "verify" ? "Your version" : "Your coding agent");
  /* What it submits and how we test it — the same for any agent, worded
     for where this one lives. */
  const route = candidateRouteOf(envState?.agent);
  const verify = record.kind === "verify";

  /* The same rows and groups as Flow A's Candidates tab. */
  const rowOf = (a) => ({
    n: a.n,
    name: `Candidate ${a.n}`,
    tried: a.title,
    /* Rejected before running: nothing scored, so no score. */
    score: a.gate ? null : typeof a.score === "number" ? a.score : 0,
    delta: typeof a.delta === "number" ? a.delta : null,
    held:
      typeof a.held === "number"
        ? { from: record.result?.heldBase ?? 0, to: a.held }
        : null,
    stage: a.accepted ? "passed" : a.gate ? "static" : "mustpass",
    result: a.accepted
      ? "Passed"
      : a.gate
        ? "Rejected before running"
        : "Broke a must-pass scenario",
    tone: a.accepted || a.gate ? null : "broke",
    note: a.why || null,
    /* Opens its per-scenario results. */
    proposals: [a],
  });
  const groups = [
    { id: "passed", label: "Passed", open: true },
    { id: "mustpass", label: "Rejected at must-pass scenarios", open: true },
    { id: "static", label: "Rejected before running", open: true },
  ]
    .map((g) => ({
      ...g,
      rows: attempts.filter((a) => rowOf(a).stage === g.id).map(rowOf),
    }))
    .filter((g) => g.rows.length);
  const seen = attempts.find((a) => a.n === open) || null;

  return (
    <Box>
      {/* ── where the check stands, and what it has spent ── */}
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.25}
        sx={{
          px: 2,
          py: 1.25,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <Iconify
          icon={
            status.key === "waiting"
              ? "eos-icons:three-dots-loading"
              : status.key === "accepted"
                ? "solar:check-circle-linear"
                : "solar:pause-circle-linear"
          }
          width={16}
          sx={{ color: "text.secondary", flexShrink: 0 }}
        />
        <Box flex={1} minWidth={0}>
          <Typography sx={{ typography: "s2", fontWeight: 600 }}>
            {status.key === "accepted"
              ? `Candidate ${accepted.n} passed`
              : status.key === "budget"
                ? status.money
                  ? `Stopped at the ${creditsLabel(record.budget)} budget after ${attempts.length} ${attempts.length === 1 ? "candidate" : "candidates"} — none passed`
                  : `All ${ATTEMPT_BUDGET} candidates checked — none passed`
                : attempts.length
                  ? `Candidate ${Math.min(attempts.length + 1, ATTEMPT_BUDGET)} of ${ATTEMPT_BUDGET}`
                  : verify
                    ? "Waiting for the first version to check"
                    : `${improver} is working on this`}
          </Typography>
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            {status.key === "waiting"
              ? attempts.length
                ? "Waiting for the next candidate — each one is checked and shown here."
                : `Each candidate is submitted as ${route.submits}. ${route.tested}`
              : status.key === "accepted"
                ? pr
                  ? `${accepted.improver} opened PR #${pr.number} on ${pr.repo} carrying this proof.`
                  : repo && !verify
                    ? "It's opening its PR with this proof."
                    : "Ship the change below; the result carries its proof."
                : "Ship this epoch's own winner, or send a new version to check."}
          </Typography>
        </Box>
        <Tooltip
          arrow
          title={
            attempts.length
              ? `Checked by Future AGI, charged like a run. ${attempts.map((a) => `Candidate ${a.n}: ${a.gate ? "rejected before running — not run, not charged" : `${TIERS[a.where]?.label || a.where} · ${creditsLabel(a.spend)}`}`).join(" · ")}.`
              : "Every candidate is checked by Future AGI and charged like a run — each says where it ran."
          }
        >
          <Typography
            sx={{
              typography: "s3",
              color: "text.secondary",
              fontVariantNumeric: "tabular-nums",
              flexShrink: 0,
            }}
          >
            {record.kind === "verify" && !session?.agentId
              ? `${creditsForUsd(total).toLocaleString()} credits, charged like a run`
              : `${attempts.length} of ${ATTEMPT_BUDGET} candidates · ${creditsForUsd(total).toLocaleString()} of ${creditsLabel(record.budget || 0)}`}
          </Typography>
        </Tooltip>
      </Stack>

      {/* ── each version checked, as on Flow A's Candidates tab ── */}
      {groups.length > 0 && (
        <Box sx={{ p: 2 }}>
          <EpochCandidatesTable
            key={groups.map((g) => `${g.id}${g.rows.length}`).join()}
            groups={groups}
            onSeeChange={(c) => setOpen(c.n)}
          />
        </Box>
      )}

      <SideDrawer open={!!seen} onClose={() => setOpen(null)} width={560}>
        {seen && (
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
                  {`Candidate ${seen.n} of ${ATTEMPT_BUDGET}`}
                </Typography>
                <Typography
                  noWrap
                  sx={{ typography: "s3", color: "text.tertiary" }}
                >
                  {seen.title}
                </Typography>
              </Box>
              <StatusBadge
                size="sm"
                role={
                  seen.accepted ? "success" : seen.gate ? "danger" : "neutral"
                }
                label={
                  seen.accepted
                    ? "passed"
                    : seen.gate
                      ? "rejected before running"
                      : "rejected"
                }
              />
              <IconButton
                size="small"
                aria-label="Close"
                onClick={() => setOpen(null)}
              >
                <Iconify icon="solar:close-linear" width={18} />
              </IconButton>
            </Stack>
            <Box sx={{ flex: 1, minHeight: 0, overflowY: "auto", pt: 1.5 }}>
              <AttemptVerdict
                attempt={seen}
                previous={attempts
                  .slice(0, attempts.indexOf(seen))
                  .reverse()
                  .find((x) => !x.gate)}
                record={record}
                name={name}
                session={session}
              />
            </Box>
          </Stack>
        )}
      </SideDrawer>
    </Box>
  );
}

ImproverAttempts.propTypes = {
  record: PropTypes.object,
  env: PropTypes.object,
  envState: PropTypes.object,
  session: PropTypes.object,
  name: PropTypes.string,
  searchSpent: PropTypes.number,
};

/* What the coding agent was sent back — and, when it passed, the proof. */
function AttemptVerdict({ attempt: a, previous, record, name, session }) {
  const [copied, setCopied] = useState(false);
  const counts = ["fixed", "broke", "same", "still-failing", "flaky"]
    .map((k) => [k, a.visible.filter((x) => x.outcome === k).length])
    .filter(([k, n]) => n || ["fixed", "broke"].includes(k));
  const copy = () => {
    try {
      navigator.clipboard?.writeText(attemptProof(record, a, name));
    } catch {
      /* clipboard unavailable */
    }
    setCopied(true);
  };
  return (
    <Stack spacing={1.5} sx={{ px: 2, pb: 2, pl: 4 }}>
      <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
        {"Commit "}
        <Box
          component="span"
          sx={{ fontFamily: MONO, color: "text.secondary" }}
        >
          {a.commit}
        </Box>
        {a.fingerprint && (
          <>
            {" + uncommitted changes "}
            <Box
              component="span"
              sx={{ fontFamily: MONO, color: "text.secondary" }}
            >
              {a.fingerprint}
            </Box>
          </>
        )}
        {a.gate
          ? " · rejected before running — nothing was scored or charged."
          : ` · ${TIERS[a.where]?.label}. ${TIERS[a.where]?.note}.`}
      </Typography>
      {!!a.files?.length && (
        <Typography sx={{ typography: "s3", color: "text.tertiary", mt: -1 }}>
          {"Diff touches "}
          <Box
            component="span"
            sx={{ fontFamily: MONO, color: "text.secondary" }}
          >
            {a.files.join(", ")}
          </Box>
        </Typography>
      )}

      <Box
        sx={{ border: "1px solid", borderColor: "divider", borderRadius: 1 }}
      >
        <Typography
          sx={{
            px: 1.5,
            py: 0.875,
            typography: "s3",
            fontWeight: 600,
            color: "text.tertiary",
            textTransform: "none",
            letterSpacing: 0.5,
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          {`Result for Candidate ${a.n}`}
        </Typography>
        <Row
          label={a.accepted ? "Passed" : "Rejected"}
          value={a.accepted ? "Proven — it can ship with this proof" : a.why}
          strong
        />
        {/* Whether its changes are moving the pass rate — against today's
            agent and against its own last attempt — so it knows whether to
            keep going this way. */}
        {!a.gate && (
          <Row
            label="Passing"
            value={[
              `${a.score}% of visible scenarios`,
              `${a.delta > 0 ? "up" : a.delta < 0 ? "down" : "no change"}${a.delta ? ` ${Math.abs(a.delta)} pts` : ""} on today's agent`,
              previous && typeof previous.score === "number"
                ? a.score > previous.score
                  ? `better than Candidate ${previous.n}`
                  : a.score < previous.score
                    ? `worse than Candidate ${previous.n}`
                    : `same as Candidate ${previous.n}`
                : null,
            ]
              .filter(Boolean)
              .join(" · ")}
            tone={a.delta < 0 ? "status.danger.fg" : undefined}
          />
        )}
        <Row
          label={`Target scenarios · ${a.visible.length}`}
          value={
            a.gate
              ? "not run"
              : counts
                  .map(([k, n]) => `${OUTCOME[k].toLowerCase()} ${n}`)
                  .join(" · ")
          }
        />
        {/* Each visible scenario's outcome — the agent may see these. */}
        {!a.gate && a.visible.length > 0 && (
          <Box
            sx={{
              maxHeight: 180,
              overflowY: "auto",
              borderTop: "1px solid",
              borderBottom: "1px solid",
              borderColor: "divider",
            }}
          >
            {a.visible.map((x) => (
              <Stack
                key={x.id}
                direction="row"
                spacing={1.25}
                sx={{ px: 1.5, pl: 4, py: 0.375 }}
              >
                <Typography
                  noWrap
                  sx={{
                    typography: "s3",
                    color: "text.secondary",
                    flex: 1,
                    minWidth: 0,
                  }}
                >
                  {scenarioTitle(x.title)}
                </Typography>
                <Typography
                  sx={{
                    typography: "s3",
                    width: 90,
                    flexShrink: 0,
                    fontWeight: 600,
                    color:
                      x.outcome === "fixed"
                        ? "status.success.fg"
                        : x.outcome === "broke"
                          ? "status.danger.fg"
                          : "text.tertiary",
                  }}
                >
                  {OUTCOME[x.outcome] || x.outcome}
                </Typography>
              </Stack>
            ))}
          </Box>
        )}
        {/* Must-pass shows pass or fail only — which one failed isn't sent,
            so the agent can't tune to it. */}
        <Row
          label={`Must-pass · ${a.mustPass.total}`}
          value={
            a.mustPass.notRun
              ? "not run"
              : a.mustPass.failed
                ? "fail — which one isn't shown to the coding agent"
                : "pass"
          }
          tone={a.mustPass.failed ? "status.danger.fg" : undefined}
        />
        {/* What the agent couldn't see, said here so the verdict reads honestly. */}
        <Row
          label="Held-back set"
          value={
            record.kind === "verify"
              ? "scored here on the held-back scenarios"
              : heldBackHiddenFrom(session?.agentId)
                ? `scored here, never sent — hidden from ${a.improver} by its scoped token`
                : `scored here, never sent — but ${a.improver}'s workspace key could read it`
          }
        />
        {a.checks.map((c) => (
          <Row
            key={c.id}
            label={c.label}
            value={c.actual || (c.pass ? "kept" : "broken")}
            tone={c.pass === false ? "status.danger.fg" : undefined}
            icon={
              c.pass === null
                ? "solar:question-circle-linear"
                : c.pass
                  ? "solar:check-circle-linear"
                  : "solar:close-circle-bold"
            }
          />
        ))}
      </Box>

      {a.accepted && (
        <Box>
          <Stack direction="row" alignItems="center" sx={{ mb: 0.75 }}>
            <Typography sx={{ typography: "s2", fontWeight: 600, flex: 1 }}>
              {record.kind === "verify" ? "Proof" : "Proof for the PR"}
            </Typography>
            <Button
              size="small"
              variant="outlined"
              onClick={copy}
              startIcon={
                <Iconify
                  icon={
                    copied ? "solar:check-circle-bold" : "solar:copy-linear"
                  }
                  width={14}
                />
              }
              sx={{ color: "text.primary", borderColor: "divider" }}
            >
              {copied ? "Copied" : "Copy proof"}
            </Button>
          </Stack>
          <Box
            component="pre"
            sx={{
              m: 0,
              p: 1.5,
              borderRadius: 1,
              bgcolor: "background.neutral",
              typography: "s3",
              fontFamily: MONO,
              whiteSpace: "pre-wrap",
              color: "text.secondary",
              maxHeight: 220,
              overflowY: "auto",
            }}
          >
            {attemptProof(record, a, name)}
          </Box>
          <Typography
            sx={{ typography: "s3", color: "text.tertiary", mt: 0.75 }}
          >
            A Future AGI check on the PR re-verifies this exact commit before
            merge.
          </Typography>
        </Box>
      )}
    </Stack>
  );
}
AttemptVerdict.propTypes = {
  attempt: PropTypes.object,
  previous: PropTypes.object,
  record: PropTypes.object,
  name: PropTypes.string,
  session: PropTypes.object,
};

function Row({ label, value, tone, icon, strong }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.25}
      sx={{
        px: 1.5,
        py: 0.75,
        "& + &": { borderTop: "1px solid", borderColor: "divider" },
      }}
    >
      {icon && (
        <Iconify
          icon={icon}
          width={14}
          sx={{ color: tone || "text.secondary", flexShrink: 0 }}
        />
      )}
      <Typography
        sx={{
          typography: "s2",
          fontWeight: strong ? 600 : 400,
          width: 230,
          flexShrink: 0,
        }}
      >
        {label}
      </Typography>
      <Typography
        sx={{
          typography: "s2",
          color: tone || "text.secondary",
          flex: 1,
          minWidth: 0,
        }}
      >
        {value}
      </Typography>
    </Stack>
  );
}
Row.propTypes = {
  label: PropTypes.string,
  value: PropTypes.string,
  tone: PropTypes.string,
  icon: PropTypes.string,
  strong: PropTypes.bool,
};
