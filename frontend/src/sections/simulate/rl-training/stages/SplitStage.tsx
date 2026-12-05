import { useRef, useState } from "react";
import { Alert, Box, Button, Link, Popover, Stack, Typography } from "@mui/material";

import ContentSkeleton from "src/components/content-skeleton";
import EmptyState from "src/components/empty-state";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import LockedVersionCard from "src/sections/simulate/environments/workspace/overview/LockedVersionCard";
import ScenarioDrawer from "src/sections/simulate/environments/workspace/scenarios/ScenarioDrawer";

import SplitTable from "../components/SplitTable";
import StageFrame, { Panel } from "../components/StageFrame";
import { useChooseSplit } from "../rlApi";
import type { RlCtx } from "../rlContext";
import { NO_FILTERS, splitCounts, splitWarnings, type SplitFilters, type SplitWarning } from "../rlSplit";
import { RL_COPY } from "../rlTraining.constants";
import type { RlSet } from "../rlTypes";

const COPY = Object.freeze({
  title: "Split and lock",
  strip: (train: number, test: number, p: number) => `Practice ${train} · Exam ${test} · ${p}% exam`,
  promise: "Your trainer can only ever open practice tasks. Exam tasks are refused to it, so the final score is one you can believe.",
  glossary: "Practice tasks are the app's train split; exam tasks are its test split.",
  howTitle: "How we chose",
  how: [
    "About 30% go to the exam. In sets large enough that 20% is 60 tasks or more, about 20%.",
    "Never fewer than 4 exam tasks and 1 practice task.",
    "Scenarios are spread so each use case has both practice and exam tasks where it has enough scenarios.",
    "The choice is fixed per scenario, not random each time: the same scenario always lands in the same set.",
    "Once a scenario has been locked into a set, it keeps that set in every later lock.",
  ],
  locked: (label: string, date: string, by: string | null) => `Locked as lock ${label} on ${date}${by ? ` by ${by}` : ""}.`,
  lockedBanner: "These versions are locked. Edits make a new, unlocked version.",
  unlocked: (label: string) => `Unlocked. Scores from lock ${label} stay, but are no longer a locked comparison.`,
  fixed: (label: string, date: string) => `Fixed by lock ${label} on ${date}`,
  roles: "Anyone who can edit can lock. Only a workspace admin or owner can unlock.",
  checks: "Release checks",
  hiddenPending: "This check is not filled in yet for any environment. Locking does not need it.",
  warnings: "Is this a fair exam?",
  show: "Show",
  empty: "This environment has no scenarios yet.",
  addScenarios: "Add scenarios",
  capped: (shown: number, total: number) => `Showing the first ${shown} of ${total} scenarios.`,
  notBacked: "Save this environment to lock a version.",
});

const CHECKS: { id: keyof NonNullable<RlCtx["releaseChecks"]>["checks"]; label: string }[] = [
  { id: "starts", label: "Starts" },
  { id: "resets", label: "Resets" },
  { id: "reference_passes", label: "Reference passes" },
  { id: "wrong_answer_fails", label: "Wrong answer fails" },
  { id: "hidden_checks_kept", label: "Hidden checks kept" },
];

const shortDate = (at: string | null) => (at ? new Date(at).toLocaleDateString(undefined, { day: "numeric", month: "short" }) : "");

const ICON: Record<SplitWarning["severity"], { icon: string; color: string }> = {
  warning: { icon: "solar:danger-triangle-linear", color: "status.warning.fg" },
  block: { icon: "solar:forbidden-circle-linear", color: "status.danger.fg" },
  info: { icon: "solar:info-circle-linear", color: "text.secondary" },
  success: { icon: "solar:check-circle-linear", color: "status.success.fg" },
};

export default function SplitStage({ ctx }: { ctx: RlCtx }) {
  const lockRef = useRef<HTMLDivElement>(null);
  const { scenarios, sets, locked } = ctx;
  const chooser = useChooseSplit(ctx.env.id);
  const [filters, setFilters] = useState<SplitFilters>(NO_FILTERS);
  const [howAnchor, setHowAnchor] = useState<HTMLElement | null>(null);
  const [openRow, setOpenRow] = useState<unknown>(null);
  const moved = ctx.setsSource === "sample" ? ctx.moved : {};
  const { train, test } = splitCounts(scenarios, sets);
  const share = scenarios.length ? Math.round((test / scenarios.length) * 100) : 0;
  const warnings = splitWarnings(scenarios, sets, ctx.route);
  const fixedReason = locked ? COPY.fixed(locked.label, shortDate(locked.lockedAt)) : null;

  const show = (w: SplitWarning) => {
    if (!w.show) return;
    setFilters({
      ...NO_FILTERS,
      set: w.show.set ?? "all",
      rule: w.show.rule ?? "",
      useCase: w.show.useCase ?? "",
      mustPass: w.show.mustPass,
      actors: w.show.actors,
    });
  };

  if (!ctx.scenariosLoading && !scenarios.length) {
    return (
      <StageFrame stage="split" title={COPY.title} onTroubleshoot={ctx.troubleshoot}>
        <EmptyState
          icon="solar:list-check-linear"
          title={COPY.empty}
          action={
            <Button size="small" variant="contained" color="primary" onClick={() => ctx.onGo?.("scenarios")}>
              {COPY.addScenarios}
            </Button>
          }
        />
      </StageFrame>
    );
  }

  return (
    <StageFrame stage="split" title={COPY.title} cli={ctx.cli} onNext={ctx.go} onTroubleshoot={ctx.troubleshoot} quietNext={!locked}>
      <Panel testId="rl-split-strip">
        <Stack direction="row" alignItems="center" spacing={1.5} sx={{ mb: 1 }}>
          <Typography sx={{ typography: "m3" }} data-testid="rl-split-counts">
            {COPY.strip(train, test, share)}
          </Typography>
          <Link component="button" type="button" underline="hover" onClick={(e) => setHowAnchor(e.currentTarget)} sx={{ typography: "s3", ml: "auto !important" }}>
            {COPY.howTitle}
          </Link>
          {!locked && ctx.backed && (
            // The lock lives below the table; this takes the user to it after a review.
            <Button
              size="small"
              variant="contained"
              color="primary"
              disabled={!ctx.canEdit}
              onClick={() => lockRef.current?.scrollIntoView?.({ behavior: "smooth", block: "start" })}
              startIcon={<Iconify icon="solar:lock-keyhole-linear" width={14} />}
              data-testid="rl-split-go-lock"
            >
              Lock these sets
            </Button>
          )}
        </Stack>
        <Box sx={{ display: "flex", height: 8, borderRadius: "4px", overflow: "hidden", bgcolor: "action.hover" }} aria-hidden>
          <Box sx={{ width: `${100 - share}%`, bgcolor: "text.secondary" }} />
          <Box sx={{ width: `${share}%`, bgcolor: "primary.main" }} />
        </Box>
        <Typography sx={{ typography: "s1", color: "text.secondary", mt: 1 }}>{COPY.promise}</Typography>
        <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 0.25 }}>{COPY.glossary}</Typography>
        {locked && (
          <Typography sx={{ typography: "s1", mt: 0.75 }} data-testid="rl-split-locked">
            {COPY.locked(locked.label, shortDate(locked.lockedAt), locked.lockedBy)}
          </Typography>
        )}
        {!locked && ctx.staleLock && (
          <Typography data-testid="rl-stale-lock" sx={{ typography: "s1", color: "text.secondary", mt: 0.75 }}>
            {`${ctx.staleLock.label} is on older versions. An edit made new versions, and they are not locked yet, so runs on them don't use a split. Lock them to train.`}
          </Typography>
        )}
        {!locked && !ctx.staleLock && ctx.lastUnlocked && (
          <Typography sx={{ typography: "s1", color: "text.secondary", mt: 0.75 }}>{COPY.unlocked(ctx.lastUnlocked.label)}</Typography>
        )}
        <Popover
          open={Boolean(howAnchor)}
          anchorEl={howAnchor}
          onClose={() => setHowAnchor(null)}
          anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
          transformOrigin={{ vertical: "top", horizontal: "right" }}
          slotProps={{ paper: { sx: { p: 2, maxWidth: 420 } } }}
        >
          <Typography sx={{ typography: "m3", mb: 1 }}>{COPY.howTitle}</Typography>
          <Stack component="ol" spacing={0.5} sx={{ m: 0, pl: 2.25 }}>
            {COPY.how.map((l) => (
              <Typography component="li" key={l} sx={{ typography: "s1" }}>
                {l}
              </Typography>
            ))}
          </Stack>
        </Popover>
      </Panel>

      {locked && <Alert severity="info">{COPY.lockedBanner}</Alert>}

      <Panel title={COPY.warnings} testId="rl-split-warnings">
        <Stack spacing={0.75}>
          {warnings.map((w) => (
            <Stack key={w.id} direction="row" spacing={1} alignItems="flex-start" data-testid={`rl-warning-${w.severity}`}>
              <Iconify icon={ICON[w.severity].icon} width={16} sx={{ color: ICON[w.severity].color, mt: "2px", flexShrink: 0 }} />
              <Typography sx={{ typography: "s1", flex: 1 }}>
                {w.text}
                {w.code && (
                  <Box component="code" sx={{ typography: "s3", color: "text.tertiary", fontFamily: "monospace", ml: 0.75 }}>
                    {w.code}
                  </Box>
                )}
              </Typography>
              {w.show && (
                <Link component="button" type="button" underline="hover" onClick={() => show(w)} sx={{ typography: "s3", flexShrink: 0 }}>
                  {COPY.show}
                </Link>
              )}
            </Stack>
          ))}
        </Stack>
      </Panel>

      {ctx.scenariosLoading || ctx.setsLoading ? (
        <ContentSkeleton variant="rows" rows={6} />
      ) : (
        <>
          {ctx.scenariosTotal > scenarios.length && (
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>{COPY.capped(scenarios.length, ctx.scenariosTotal)}</Typography>
          )}
          <SplitTable
            rows={scenarios}
            sets={sets}
            moved={moved}
            fixedReason={fixedReason}
            canEdit={ctx.canEdit}
            filters={filters}
            onFilters={setFilters}
            onMove={(key: string, set: RlSet) => chooser.choose(key, set)}
            onOpen={setOpenRow}
          />
        </>
      )}

      {ctx.releaseChecks && (
        <Panel title={COPY.checks} testId="rl-release-checks">
          <Stack direction="row" spacing={1} sx={{ flexWrap: "wrap", rowGap: 1 }}>
            {CHECKS.map((c) => {
              const v = ctx.releaseChecks?.checks?.[c.id] ?? "pending";
              return (
                <StatusBadge
                  key={c.id}
                  role={v === "passed" ? "success" : v === "failed" ? "danger" : "neutral"}
                  variant="badge"
                  label={`${c.label}: ${v === "passed" ? "Passed" : v === "failed" ? "Failed" : "Pending"}`}
                />
              );
            })}
          </Stack>
          {ctx.releaseChecks.checks?.hidden_checks_kept !== "passed" && (
            <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 1 }}>{COPY.hiddenPending}</Typography>
          )}
        </Panel>
      )}

      <Box ref={lockRef} sx={{ scrollMarginTop: 16 }}>
        <Typography sx={{ typography: "s3", color: "text.secondary", mb: 1 }}>{COPY.roles}</Typography>
        {ctx.backed ? (
          <LockedVersionCard envId={ctx.env.id} onGo={ctx.onGo} showSplitLink={false} />
        ) : (
          <Panel>
            <Typography sx={{ typography: "s1", color: "text.secondary" }}>{COPY.notBacked}</Typography>
          </Panel>
        )}
      </Box>
      {!ctx.canEdit && <Typography sx={{ typography: "s3", color: "text.tertiary" }}>{RL_COPY.viewer("change the split")}</Typography>}

      <ScenarioDrawer envId={ctx.env.id} row={openRow as never} onClose={() => setOpenRow(null)} locked />
    </StageFrame>
  );
}
