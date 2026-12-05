import { useState, type ReactNode } from "react";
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

import CodeBlock from "src/components/code-block";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";

import { CHECKED_BY, gradeWhy, NO_GRADE_LABEL, trainerSeesCode } from "../rlGrading";
import type { NoGradeStatus, NotScoredCode, Reward, RlRuleResult, RlTranscriptLine } from "../rlTypes";

const RESULT: Record<RlRuleResult["result"], { label: string; icon: string; color: string }> = {
  held: { label: "Held", icon: "solar:check-circle-bold", color: "status.success.fg" },
  failed: { label: "Failed", icon: "solar:close-circle-bold", color: "status.danger.fg" },
  undecided: { label: "Couldn't decide", icon: "solar:question-circle-linear", color: "text.secondary" },
};

const WHO: Record<RlTranscriptLine["who"], string> = { customer: "Customer", agent: "Agent", tool: "Tool", system: "Environment" };

export function GradeBadge({ reward, status, size = "md" }: { reward: Reward; status?: NoGradeStatus | null; size?: "md" | "sm" }) {
  if (status) return <StatusBadge role="neutral" variant="badge" size={size} label={NO_GRADE_LABEL[status]} dot={false} />;
  if (reward == null) return <StatusBadge role="neutral" variant="badge" size={size} label="Not scored" dot={false} />;
  return reward === 1 ? (
    <StatusBadge role="success" size={size} label="Pass · 1" />
  ) : (
    <StatusBadge role="danger" size={size} label="Fail · 0" />
  );
}

export interface AttemptLike {
  reward: Reward;
  rules: RlRuleResult[];
  transcript: RlTranscriptLine[];
  notScored?: NotScoredCode | null;
  status?: NoGradeStatus | null;
  why?: string;
}

interface AttemptViewProps {
  attempt: AttemptLike;
  // How many transcript lines to show (a try plays in, one line at a time).
  shown?: number;
  savedAs?: ReactNode;
  compact?: boolean;
  // Hide the grade header (step 4's examples draw their own).
  hideGrade?: boolean;
}

/*
  One attempt: its grade and why, each pass rule with how it was checked and
  its evidence, the transcript, and what the trainer would receive. Used for
  sample tries (step 2), step 4's examples and step 8's attempt drawer, so an
  attempt reads the same everywhere.
*/
export default function AttemptView({ attempt, shown, savedAs, compact = false, hideGrade = false }: AttemptViewProps) {
  const [line, setLine] = useState<number | null>(null);
  const [engineers, setEngineers] = useState(false);
  const lines = shown == null ? attempt.transcript : attempt.transcript.slice(0, shown);
  const taskRules = attempt.rules.filter((r) => !r.worker);
  const workerRules = attempt.rules.filter((r) => r.worker);
  const graded = shown == null || shown >= attempt.transcript.length;

  const ruleTable = (rules: RlRuleResult[], label: string) => (
    <Table size="small" aria-label={label}>
      <TableHead>
        <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
          <TableCell>Pass rule</TableCell>
          <TableCell>Checked by</TableCell>
          <TableCell>Result</TableCell>
          {!compact && <TableCell>Evidence</TableCell>}
        </TableRow>
      </TableHead>
      <TableBody>
        {rules.map((r) => {
          const res = RESULT[r.result];
          return (
            <TableRow key={r.id} sx={{ height: ROW_HEIGHT.default }}>
              <TableCell sx={{ maxWidth: 260 }}>
                <Typography sx={{ typography: "s1" }}>{r.name}</Typography>
                {r.worker && <Typography sx={{ typography: "s3", color: "text.tertiary" }}>A helper: {r.worker}</Typography>}
              </TableCell>
              <TableCell sx={{ whiteSpace: "nowrap" }}>{r.verifier ? CHECKED_BY[r.verifier] : "-"}</TableCell>
              <TableCell sx={{ whiteSpace: "nowrap" }}>
                <Stack direction="row" spacing={0.75} alignItems="center">
                  <Iconify icon={res.icon} width={14} sx={{ color: res.color }} />
                  <Typography sx={{ typography: "s1" }}>{res.label}</Typography>
                </Stack>
              </TableCell>
              {!compact && (
                <TableCell sx={{ maxWidth: 320 }}>
                  {r.evidence ? (
                    r.line != null ? (
                      <Link component="button" type="button" underline="hover" onClick={() => setLine(r.line ?? null)} sx={{ typography: "s1", textAlign: "left" }}>
                        {r.evidence}
                      </Link>
                    ) : (
                      <Typography sx={{ typography: "s1", color: "text.secondary" }}>{r.evidence}</Typography>
                    )
                  ) : (
                    <Typography sx={{ typography: "s1", color: "text.tertiary" }}>-</Typography>
                  )}
                </TableCell>
              )}
            </TableRow>
          );
        })}
      </TableBody>
    </Table>
  );

  return (
    <Stack spacing={1.5} data-testid="rl-attempt-view">
      {!hideGrade && graded && (
        <Box>
          <Stack direction="row" spacing={1} alignItems="center">
            <Typography sx={{ typography: "m1" }}>
              {attempt.status ? NO_GRADE_LABEL[attempt.status] : attempt.reward == null ? "Not scored" : attempt.reward === 1 ? "Pass" : "Fail"}
            </Typography>
            <GradeBadge reward={attempt.reward} status={attempt.status} size="sm" />
          </Stack>
          <Typography sx={{ typography: "s1", color: "text.secondary" }}>{attempt.why ?? gradeWhy(attempt)}</Typography>
        </Box>
      )}

      {graded && taskRules.length > 0 && ruleTable(taskRules, "Pass rules")}
      {graded && workerRules.length > 0 && (
        <Box>
          <Typography sx={{ typography: "s3", color: "text.secondary", mb: 0.5 }}>Checks on helpers. These never change the grade.</Typography>
          {ruleTable(workerRules, "Checks on helpers")}
        </Box>
      )}

      <Box>
        <Typography sx={{ typography: "m3", mb: 0.75 }}>Transcript</Typography>
        <Stack spacing={0.5}>
          {lines.map((l, i) => (
            <Stack
              key={i}
              direction="row"
              spacing={1}
              sx={{
                px: 0.75,
                py: 0.25,
                borderRadius: "4px",
                bgcolor: line === i ? "action.selected" : "transparent",
              }}
            >
              <Typography sx={{ typography: "s3", color: "text.tertiary", width: 80, flexShrink: 0, pt: "1px" }}>{WHO[l.who]}</Typography>
              <Typography
                sx={{
                  typography: "s1",
                  color: l.who === "tool" || l.who === "system" ? "text.secondary" : "text.primary",
                  fontFamily: l.who === "tool" ? "monospace" : undefined,
                  minWidth: 0,
                  overflowWrap: "anywhere",
                }}
              >
                {l.text}
              </Typography>
            </Stack>
          ))}
        </Stack>
      </Box>

      {graded && !attempt.status && (
        <Box>
          <ButtonBase onClick={() => setEngineers((v) => !v)} aria-expanded={engineers} sx={{ gap: 0.5, borderRadius: "4px" }}>
            <Iconify icon={engineers ? "solar:alt-arrow-up-linear" : "solar:alt-arrow-down-linear"} width={14} sx={{ color: "text.secondary" }} />
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>For engineers: what the trainer would receive</Typography>
          </ButtonBase>
          <Collapse in={engineers} unmountOnExit>
            <Box sx={{ mt: 0.75 }}>
              <CodeBlock code={trainerSeesCode({ reward: attempt.reward, rules: attempt.rules, code: attempt.notScored ?? null })} ariaLabel="Copy what the trainer receives" />
              <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 0.5 }}>
                Your trainer gets each rule&apos;s result by name, never the evidence. The evidence shows only here.
              </Typography>
            </Box>
          </Collapse>
        </Box>
      )}

      {savedAs && <Box sx={{ typography: "s3", color: "text.secondary" }}>{savedAs}</Box>}
    </Stack>
  );
}
