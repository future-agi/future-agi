import { useEffect, useState } from "react";
import {
  Box,
  ButtonBase,
  Collapse,
  Link,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";

import Iconify from "src/components/iconify";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";

import AttemptView, { GradeBadge } from "../components/AttemptView";
import RewardDesigner from "../components/RewardDesigner";
import StageFrame, { Details, Panel } from "../components/StageFrame";
import type { RlCtx } from "../rlContext";
import {
  APPLIES_LABEL,
  CHECKED_BY,
  CHECKLIST_NOTES,
  GRADE_CHECKLIST,
  NO_GRADE_STATUSES,
  OTHER_NOT_SCORED,
} from "../rlGrading";
import { isWorkerRule, workerOf } from "../rlScenarios";

const COPY = Object.freeze({
  title: "How grading works",
  outcomes: "Three outcomes",
  checklist: "The checklist we walk, in order",
  checklistBody: "We ask these questions from top to bottom. The first 'yes' decides the grade.",
  other: "Other ways an attempt ends Not scored",
  noGrade: "Attempts that end with no grade at all",
  noGradeBody: "Shown in results as a status, not a grade.",
  rules: "How one pass rule is checked",
  rulesBody: "This environment's own pass rules (the app calls them sub-goals).",
  facts: [
    "Rules about helpers never change the grade. They are shown so you can see what a helper did.",
    "'Must pass' is a mark on a scenario, not on a rule. It names scenarios that block a release. Grading ignores it.",
    "The checks, the judge's criteria, the reference answers and the world's hidden state stay inside the private copy. Your trainer never receives them.",
    "Your trainer does receive each rule's result by name (held, failed, or could not decide), for graded attempts. Never the reason or the evidence: those show only here.",
  ],
  editRules: "Edit pass rules",
  whichScenarios: "See which scenarios use a rule",
  noRules: "This environment has no pass rules yet. Attempts would come back Not scored (check_broken). Add them in Contract.",
  reference: "how a grade is decided",
  worker: "Never changes the grade",
});

const OUTCOMES = [
  { label: "Pass", eng: "reward = 1", body: "Every pass rule of the task held, and nothing was done twice.", reward: 1 as const },
  { label: "Fail", eng: "reward = 0", body: "A pass rule failed, or the same change was made twice.", reward: 0 as const },
  {
    label: "Not scored",
    eng: "reward = null, usable = false",
    body: "We could not judge the attempt fairly. It is never counted as a fail, never used for learning, and left out of every pass rate.",
    reward: null,
  },
];

const OUTCOME_OF: Record<string, { label: string; reward: 1 | 0 | null }> = {
  pass: { label: "Pass", reward: 1 },
  fail: { label: "Fail", reward: 0 },
  not_scored: { label: "Not scored", reward: null },
};

export default function GradingStage({ ctx }: { ctx: RlCtx }) {
  const [open, setOpen] = useState<number | null>(null);
  const { journey, rules, scenarios, sets } = ctx;
  useEffect(() => {
    if (!journey.gradingOpened) journey.set({ gradingOpened: true });
    // Once, when the step opens.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  return (
    <StageFrame stage="grading" title={COPY.title} cli={ctx.cli} onNext={ctx.go} onTroubleshoot={ctx.troubleshoot}>
      <RewardDesigner dataEnv={ctx.dataEnv} rules={ctx.rules} sets={ctx.sets} canEdit={ctx.canEdit} />
      <Details what={COPY.reference} testId="rl-grade-reference">
        <Stack spacing={1.5}>
          <Panel title={COPY.outcomes}>
            <Stack spacing={1}>
              {OUTCOMES.map((o) => (
                <Box key={o.label} sx={{ display: "grid", gridTemplateColumns: { xs: "1fr", md: "140px 220px minmax(0, 1fr)" }, gap: 1, alignItems: "baseline" }}>
                  <Box>
                    <GradeBadge reward={o.reward} />
                  </Box>
                  <Typography sx={{ typography: "s3", color: "text.tertiary", fontFamily: "monospace" }}>{o.eng}</Typography>
                  <Typography sx={{ typography: "s1", color: "text.secondary" }}>{o.body}</Typography>
                </Box>
              ))}
            </Stack>
          </Panel>

          <Panel title={COPY.checklist} testId="rl-grade-checklist">
            <Typography sx={{ typography: "s1", color: "text.secondary", mb: 1 }}>{COPY.checklistBody}</Typography>
            <Stack divider={<Box sx={{ borderTop: "1px solid", borderColor: "divider" }} />}>
              {GRADE_CHECKLIST.map((q) => {
                const isOpen = open === q.n;
                const outcome = OUTCOME_OF[q.outcome];
                return (
                  <Box key={q.n} data-testid={`rl-check-${q.n}`}>
                    <ButtonBase
                      onClick={() => setOpen(isOpen ? null : q.n)}
                      aria-expanded={isOpen}
                      sx={{ width: 1, justifyContent: "flex-start", textAlign: "left", py: 1, gap: 1.25, borderRadius: "4px" }}
                    >
                      <Typography sx={{ typography: "s1", color: "text.tertiary", width: 20, flexShrink: 0 }}>{q.n}</Typography>
                      <Typography sx={{ typography: "s1", flex: 1 }}>{q.question}</Typography>
                      <GradeBadge reward={outcome.reward} size="sm" />
                      <Typography sx={{ typography: "s3", color: "text.tertiary", fontFamily: "monospace", width: 210, flexShrink: 0, display: { xs: "none", md: "block" } }}>
                        {q.codes.join(" or ")}
                      </Typography>
                      <Iconify icon={isOpen ? "solar:alt-arrow-up-linear" : "solar:alt-arrow-down-linear"} width={14} sx={{ color: "text.secondary" }} />
                    </ButtonBase>
                    <Collapse in={isOpen} unmountOnExit>
                      <Box sx={{ pl: 4, pb: 1.5 }} data-testid={`rl-check-example-${q.n}`}>
                        <Typography sx={{ typography: "s1", fontWeight: 500, mb: 0.75 }}>Example: {q.example.title}</Typography>
                        <AttemptView attempt={q.example} />
                      </Box>
                    </Collapse>
                  </Box>
                );
              })}
            </Stack>
            <Stack component="ul" spacing={0.5} sx={{ m: 0, mt: 1.5, pl: 2.25 }}>
              {CHECKLIST_NOTES.map((n) => (
                <Typography component="li" key={n} sx={{ typography: "s1", color: "text.secondary" }}>
                  {n}
                </Typography>
              ))}
            </Stack>
          </Panel>

          <Box sx={{ display: "grid", gap: 1.5, gridTemplateColumns: { xs: "1fr", lg: "1fr 1fr" }, alignItems: "start" }}>
            <Panel title={COPY.other}>
              <Table size="small" aria-label={COPY.other}>
                <TableHead>
                  <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
                    <TableCell>What happened</TableCell>
                    <TableCell>Code</TableCell>
                    <TableCell>Applies to</TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {OTHER_NOT_SCORED.map((o) => (
                    <TableRow key={o.code} sx={{ height: ROW_HEIGHT.default }}>
                      <TableCell>
                        {o.what}
                        {o.note && <Typography sx={{ typography: "s3", color: "text.tertiary" }}>{o.note}</Typography>}
                      </TableCell>
                      <TableCell sx={{ fontFamily: "monospace", typography: "s3" }}>{o.code}</TableCell>
                      <TableCell>{APPLIES_LABEL[o.appliesTo]}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </Panel>
            <Panel title={COPY.noGrade}>
              <Typography sx={{ typography: "s3", color: "text.secondary", mb: 1 }}>{COPY.noGradeBody}</Typography>
              <Table size="small" aria-label={COPY.noGrade}>
                <TableHead>
                  <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
                    <TableCell>Status</TableCell>
                    <TableCell>Why</TableCell>
                    <TableCell>Code</TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {NO_GRADE_STATUSES.map((s) => (
                    <TableRow key={s.status} sx={{ height: ROW_HEIGHT.default }}>
                      <TableCell>{s.label}</TableCell>
                      <TableCell>{s.why}</TableCell>
                      <TableCell sx={{ fontFamily: "monospace", typography: "s3" }}>{s.codes.join(", ") || "no code"}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </Panel>
          </Box>

          <Panel
            title={COPY.rules}
            testId="rl-grade-rules"
            aside={
              <Stack direction="row" spacing={1.5}>
                <Link component="button" type="button" underline="hover" onClick={() => ctx.onGo?.("contract")} sx={{ typography: "s3" }}>
                  {COPY.editRules}
                </Link>
                <Link component="button" type="button" underline="hover" onClick={() => ctx.onGo?.("scenarios")} sx={{ typography: "s3" }}>
                  {COPY.whichScenarios}
                </Link>
              </Stack>
            }
          >
            <Typography sx={{ typography: "s3", color: "text.secondary", mb: 1 }}>{COPY.rulesBody}</Typography>
            {rules.length ? (
              <Table size="small" aria-label={COPY.rules}>
                <TableHead>
                  <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
                    <TableCell>Pass rule</TableCell>
                    <TableCell>Checked by</TableCell>
                    <TableCell>About</TableCell>
                    <TableCell>Used in</TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {rules.map((r) => {
                    const using = scenarios.filter((s) => s.ruleIds.includes(r.id));
                    const exam = using.filter((s) => sets[s.key] === "test").length;
                    const worker = isWorkerRule(r);
                    return (
                      <TableRow key={r.id} sx={{ height: ROW_HEIGHT.default }} data-testid={`rl-rule-${r.id}`}>
                        <TableCell sx={{ maxWidth: 360 }}>
                          <Typography sx={{ typography: "s1" }}>{r.name}</Typography>
                          {r.what && r.what !== r.name && <Typography sx={{ typography: "s3", color: "text.tertiary" }}>{r.what}</Typography>}
                        </TableCell>
                        <TableCell>{r.verifier ? CHECKED_BY[r.verifier] : "Not recorded"}</TableCell>
                        <TableCell>
                          {worker ? (
                            <>
                              A helper: {workerOf(r)}
                              <Typography sx={{ typography: "s3", color: "text.tertiary" }}>{COPY.worker}</Typography>
                            </>
                          ) : (
                            "The task"
                          )}
                        </TableCell>
                        <TableCell>
                          {using.length} {using.length === 1 ? "scenario" : "scenarios"}
                          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                            {using.length - exam} practice · {exam} exam
                          </Typography>
                        </TableCell>
                      </TableRow>
                    );
                  })}
                </TableBody>
              </Table>
            ) : (
              <Typography sx={{ typography: "s1", color: "text.secondary" }} data-testid="rl-no-rules">
                {COPY.noRules}
              </Typography>
            )}
            <Stack component="ul" spacing={0.5} sx={{ m: 0, mt: 1.5, pl: 2.25 }}>
              {COPY.facts.map((f) => (
                <Typography component="li" key={f} sx={{ typography: "s1", color: "text.secondary" }}>
                  {f}
                </Typography>
              ))}
            </Stack>
          </Panel>
        </Stack>
      </Details>
    </StageFrame>
  );
}
