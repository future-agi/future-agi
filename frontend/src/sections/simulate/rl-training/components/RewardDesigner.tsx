import { useMemo, useState, type ReactNode } from "react";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  FormControlLabel,
  Radio,
  RadioGroup,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";

import CodeBlock from "src/components/code-block";
import Iconify from "src/components/iconify";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import ViewerLock from "src/sections/simulate/environments/components/ViewerLock";

import { useRewardPreview, useRewardVersions, type RlDataEnv } from "../rlApi";
import { CHECKED_BY, PARTIAL_SNIPPET, gradeWhy } from "../rlGrading";
import {
  CUSTOM_TEMPLATES,
  MAX_CAP,
  defaultReward,
  rewardLabel,
  rewardProblems,
  scoreAttempt,
  trainerPayload,
  type CustomKind,
  type RewardConfig,
  type RewardMode,
} from "../rlReward";
import { isWorkerRule } from "../rlScenarios";
import type { RlAttempt, RlPassRule, RlRuleResult, RlSet } from "../rlTypes";
import { GradeBadge } from "./AttemptView";
import { StatusTag } from "./CliStrip";
import { Details } from "./StageFrame";

const COPY = Object.freeze({
  follow: "Follow one attempt",
  followHint: "Pick a sample attempt and watch it become a grade, then the number your trainer learns from.",
  box1: "Each pass rule is checked",
  box2: "The attempt gets a grade",
  box3: "Your trainer gets",
  helper: "A helper's rule. Never counts.",
  noRules: "No pass rule could be checked.",
  strictAlways: "Strict grade, always sent too",
  notScored: "Not scored",
  notScoredBody: "Never used for learning, never counted as a fail.",
  payload: "the exact payload",
  choose: "What should your trainer learn from?",
  modes: {
    strict: { label: "Strict", body: "1 when every pass rule holds, else 0. The default and the safest." },
    parts: { label: "Partial credit", body: "Credit for each pass rule (sub-goal) that held, with your weights. For when full passes are too rare to learn from." },
    custom: { label: "Custom", body: "Your own scoring: Python, an AI judge's rubric, or plain words with examples." },
  } as Record<RewardMode, { label: string; body: string }>,
  weight: "Weight",
  mustPass: "Must pass",
  mustPassHint: "If a must-pass rule fails, the attempt earns 0.",
  helpersSkip: "Rules about helpers never count toward the reward.",
  when: "When the trainer gets it",
  end: "Once, when the attempt ends",
  endBody: "The weighted share of held rules, times the cap. A full pass is always 1.",
  step: "A little at each step",
  stepBody: "Small rewards as rules hold, handed back at the end so the total equals the strict grade. Only helps trainers that learn per step.",
  cap: "Most a partial attempt can earn",
  capHint: (max: number) => `Keeps partial credit below a real pass. Up to ${max}.`,
  kinds: { python: "Python", judge: "AI judge rubric", words: "Plain words" } as Record<CustomKind, string>,
  kindHints: {
    python: "Runs inside the private copy with the attempt's pass rules, transcript and tool calls. Your trainer never sees the code.",
    judge: "An AI judge reads the transcript against your rubric and returns 0 to 1.",
    words: "Describe what good looks like. We turn it into a judge, checked against your two examples.",
  } as Record<CustomKind, string>,
  good: "A good attempt (should score high)",
  bad: "A bad attempt (should score low)",
  gameable: "Before training starts, a cheating AI tries to score high without doing the job, and you see what it found. (Planned.)",
  notLive: "Not live yet. Until it is, your trainer can build partial credit itself from each rule's result.",
  todayCode: "the code for today",
  todayWarn: "This can change what your AI aims for. Keep the strict grade as your measure.",
  save: "Save as reward",
  saved: (v: string, label: string) => `${v} (${label}) is on for new attempts. Attempts already graded keep their version.`,
  versions: "Reward versions",
  v1: "v1 · Strict",
  reset: "Back to Strict",
});

const num = (n: number | null) => (n == null ? COPY.notScored : n.toFixed(2));

function ruleIcon(r: RlRuleResult) {
  if (r.result === "held") return { icon: "solar:check-circle-bold", color: "status.success.fg" };
  if (r.result === "failed") return { icon: "solar:close-circle-bold", color: "status.danger.fg" };
  return { icon: "solar:question-circle-linear", color: "text.tertiary" };
}

// A short name for a sample attempt in the picker: its grade, and the failed rule if any.
function attemptLabel(a: RlAttempt) {
  if (a.reward == null) return COPY.notScored;
  if (a.reward === 1) return "A pass";
  const failed = a.rules.filter((r) => !r.worker && r.result === "failed");
  return failed.length ? `Fails '${failed[0].name}'` : "A fail";
}

function FlowBox({ n, title, children, testId }: { n: number; title: string; children: ReactNode; testId: string }) {
  return (
    <Box data-testid={testId} sx={{ border: "1px solid", borderColor: "divider", borderRadius: "8px", p: 1.5, minWidth: 0, bgcolor: "background.paper" }}>
      <Stack direction="row" spacing={0.75} alignItems="center" sx={{ mb: 1 }}>
        <Box
          component="span"
          sx={{ width: 18, height: 18, borderRadius: "50%", bgcolor: "action.selected", color: "text.secondary", display: "inline-grid", placeItems: "center", typography: "s3", flexShrink: 0 }}
        >
          {n}
        </Box>
        <Typography sx={{ typography: "s3", fontWeight: 600, color: "text.secondary" }}>{title}</Typography>
      </Stack>
      {children}
    </Box>
  );
}

const Arrow = () => (
  <Box sx={{ display: { xs: "none", md: "grid" }, placeItems: "center", color: "text.disabled" }}>
    <Iconify icon="solar:arrow-right-linear" width={18} />
  </Box>
);

interface RewardDesignerProps {
  dataEnv: RlDataEnv;
  rules: RlPassRule[];
  sets: Record<string, RlSet>;
  canEdit: boolean;
}

/*
  Step 4: one sample attempt followed from its pass rules to its grade to the
  number the trainer learns from, with the reward choice right under it, so a
  change of reward shows up in box 3 at once. Strict, partial credit (sub-goal
  level) or custom. Saving makes a reward version. Sample until the reward
  route exists.
*/
export default function RewardDesigner({ dataEnv, rules, sets, canEdit }: RewardDesignerProps) {
  const versions = useRewardVersions(dataEnv.id);
  const preview = useRewardPreview(dataEnv, sets);
  const active = versions.data.active;
  const [cfg, setCfg] = useState<RewardConfig>(() => active?.config ?? defaultReward());
  const [pick, setPick] = useState(0);
  const [justSaved, setJustSaved] = useState<string | null>(null);
  const taskRules = rules.filter((r) => !isWorkerRule(r));
  const set = (patch: Partial<RewardConfig>) => {
    setJustSaved(null);
    setCfg((c) => ({ ...c, ...patch }));
  };
  const problems = rewardProblems(cfg, taskRules.map((r) => r.id));
  const attempts = preview.data;
  const attempt = attempts[Math.min(pick, attempts.length - 1)] ?? null;
  const score = useMemo(() => (attempt ? scoreAttempt(attempt.rules, cfg, attempt.reward) : null), [attempt, cfg]);
  const nextVersion = `v${versions.data.rewards.length + 2}`;
  const version = cfg.mode === "strict" ? "v1" : nextVersion;
  const payload = score ? trainerPayload(score, version) : null;

  const save = () => {
    const v = versions.save(cfg, rewardLabel(cfg));
    setJustSaved(v);
  };

  return (
    <Stack spacing={2} data-testid="rl-reward">
      <Box>
        <Stack direction={{ xs: "column", md: "row" }} spacing={1.5} alignItems={{ md: "center" }} justifyContent="space-between" sx={{ mb: 1.25 }}>
          <Box>
            <Typography sx={{ typography: "m3" }}>{COPY.follow}</Typography>
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>{COPY.followHint}</Typography>
          </Box>
          {attempts.length > 1 && (
            <ToggleButtonGroup
              exclusive
              size="small"
              value={Math.min(pick, attempts.length - 1)}
              onChange={(_, v: number | null) => v != null && setPick(v)}
              aria-label="Sample attempt"
              data-testid="rl-grade-pick"
            >
              {attempts.map((a, i) => (
                <ToggleButton key={a.id} value={i} sx={{ px: 1.25, py: 0.25, textTransform: "none" }}>
                  {attemptLabel(a)}
                </ToggleButton>
              ))}
            </ToggleButtonGroup>
          )}
        </Stack>

        {attempt && score && (
          <Box
            data-testid="rl-grade-flow"
            sx={{ display: "grid", gap: 1, alignItems: "stretch", gridTemplateColumns: { xs: "1fr", md: "minmax(0, 1.3fr) 24px minmax(0, 1fr) 24px minmax(0, 1fr)" } }}
          >
            <FlowBox n={1} title={COPY.box1} testId="rl-flow-rules">
              <Typography noWrap sx={{ typography: "s3", color: "text.tertiary", mb: 0.75 }}>
                {attempt.task}
              </Typography>
              {attempt.rules.length ? (
                <Stack spacing={0.75}>
                  {attempt.rules.map((r) => {
                    const ic = ruleIcon(r);
                    const helper = Boolean(r.worker);
                    return (
                      <Stack key={r.id} direction="row" spacing={0.75} alignItems="flex-start" sx={{ opacity: helper ? 0.6 : 1 }}>
                        <Iconify icon={ic.icon} width={16} sx={{ color: ic.color, mt: "2px", flexShrink: 0 }} aria-label={r.result} />
                        <Box sx={{ minWidth: 0 }}>
                          <Typography sx={{ typography: "s1" }}>{r.name}</Typography>
                          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                            {helper ? COPY.helper : `Checked by ${r.verifier ? CHECKED_BY[r.verifier] ?? r.verifier : "code"}`}
                          </Typography>
                        </Box>
                      </Stack>
                    );
                  })}
                </Stack>
              ) : (
                <Typography sx={{ typography: "s1", color: "text.secondary" }}>{COPY.noRules}</Typography>
              )}
            </FlowBox>
            <Arrow />
            <FlowBox n={2} title={COPY.box2} testId="rl-flow-grade">
              <Box sx={{ mb: 1 }}>
                <GradeBadge reward={attempt.reward} />
              </Box>
              <Typography sx={{ typography: "s1", color: "text.secondary" }}>{gradeWhy(attempt)}</Typography>
            </FlowBox>
            <Arrow />
            <FlowBox n={3} title={COPY.box3} testId="rl-flow-reward">
              <Typography sx={{ typography: "m1", fontVariantNumeric: "tabular-nums" }} data-testid="rl-flow-reward-value">
                {num(score.reward)}
              </Typography>
              <Typography sx={{ typography: "s3", color: "text.tertiary", mb: 1 }}>
                {rewardLabel(cfg)} · {version}
              </Typography>
              {score.reward == null ? (
                <Typography sx={{ typography: "s1", color: "text.secondary" }}>{COPY.notScoredBody}</Typography>
              ) : (
                <Stack spacing={0.5}>
                  {score.steps && (
                    <Typography sx={{ typography: "s3", color: "text.secondary", fontVariantNumeric: "tabular-nums" }}>
                      {score.steps.map((x) => (x.delta >= 0 ? `+${x.delta}` : `${x.delta}`)).join("  ")}
                    </Typography>
                  )}
                  <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                    {COPY.strictAlways}: {score.strict}
                  </Typography>
                  <Typography sx={{ typography: "s3", color: "text.secondary" }}>{score.why}</Typography>
                </Stack>
              )}
              {payload && (
                <Box sx={{ mt: 1 }}>
                  <Details what={COPY.payload} testId="rl-flow-payload">
                    <CodeBlock code={JSON.stringify(payload, null, 2)} ariaLabel="Copy the trainer's payload" />
                  </Details>
                </Box>
              )}
            </FlowBox>
          </Box>
        )}
      </Box>

      <Box sx={{ border: "1px solid", borderColor: "divider", borderRadius: "8px", p: 2 }}>
        <Stack direction="row" spacing={1} alignItems="center" sx={{ mb: 1 }}>
          <Typography sx={{ typography: "m3" }}>{COPY.choose}</Typography>
          <StatusTag status="planned" />
        </Stack>
        <Stack direction="row" role="radiogroup" aria-label={COPY.choose} spacing={1} sx={{ flexWrap: "wrap", rowGap: 1, mb: 0.75 }}>
          {(Object.keys(COPY.modes) as RewardMode[]).map((m) => {
            const on = cfg.mode === m;
            return (
              <Button
                key={m}
                role="radio"
                aria-checked={on}
                data-testid={`rl-reward-mode-${m}`}
                size="small"
                variant="outlined"
                color={on ? "primary" : "inherit"}
                onClick={() => set({ mode: m })}
                startIcon={<Iconify icon={on ? "solar:record-circle-bold" : "solar:record-circle-linear"} width={16} />}
                sx={on ? { bgcolor: "action.selected", borderColor: "primary.main", color: "primary.main" } : undefined}
              >
                {COPY.modes[m].label}
              </Button>
            );
          })}
        </Stack>
        <Typography sx={{ typography: "s3", color: "text.secondary", mb: cfg.mode === "strict" ? 1.5 : 2 }}>{COPY.modes[cfg.mode].body}</Typography>

        {cfg.mode === "parts" && (
          <Box sx={{ display: "grid", gap: 2.5, gridTemplateColumns: { xs: "1fr", lg: "minmax(0, 1.4fr) minmax(0, 1fr)" }, mb: 2 }}>
            <Box>
              <Table size="small" aria-label="Pass rules and weights">
                <TableHead>
                  <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
                    <TableCell>Pass rule</TableCell>
                    <TableCell sx={{ width: 110 }}>{COPY.weight}</TableCell>
                    <TableCell sx={{ width: 100 }}>{COPY.mustPass}</TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {taskRules.map((r) => (
                    <TableRow key={r.id} sx={{ height: ROW_HEIGHT.default }} data-testid={`rl-reward-rule-${r.id}`}>
                      <TableCell>{r.name}</TableCell>
                      <TableCell>
                        <TextField
                          size="small"
                          type="number"
                          value={cfg.weights[r.id] ?? 1}
                          onChange={(e) => set({ weights: { ...cfg.weights, [r.id]: Math.max(0, Number(e.target.value) || 0) } })}
                          inputProps={{ min: 0, step: 1, "aria-label": `Weight for ${r.name}` }}
                          sx={{ width: 80 }}
                        />
                      </TableCell>
                      <TableCell>
                        <Checkbox
                          size="small"
                          checked={Boolean(cfg.mustPass[r.id])}
                          onChange={(e) => set({ mustPass: { ...cfg.mustPass, [r.id]: e.target.checked } })}
                          inputProps={{ "aria-label": `${r.name} must pass` }}
                        />
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
              <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 0.5 }}>
                {COPY.mustPassHint}
                {rules.length > taskRules.length ? ` ${COPY.helpersSkip}` : ""}
              </Typography>
            </Box>
            <Stack spacing={1.5}>
              <Box>
                <Typography sx={{ typography: "s1", fontWeight: 500, mb: 0.25 }}>{COPY.when}</Typography>
                <RadioGroup value={cfg.timing} onChange={(e) => set({ timing: e.target.value as RewardConfig["timing"] })}>
                  <FormControlLabel value="end" control={<Radio size="small" />} label={<Typography sx={{ typography: "s1" }}>{COPY.end}</Typography>} />
                  <Typography sx={{ typography: "s3", color: "text.secondary", ml: 4, mt: -0.5, mb: 0.75 }}>{COPY.endBody}</Typography>
                  <FormControlLabel value="step" control={<Radio size="small" />} label={<Typography sx={{ typography: "s1" }}>{COPY.step}</Typography>} />
                  <Typography sx={{ typography: "s3", color: "text.secondary", ml: 4, mt: -0.5 }}>{COPY.stepBody}</Typography>
                </RadioGroup>
              </Box>
              {cfg.timing === "end" && (
                <TextField
                  size="small"
                  type="number"
                  label={COPY.cap}
                  value={cfg.cap}
                  onChange={(e) => set({ cap: Number(e.target.value) })}
                  inputProps={{ min: 0.05, max: MAX_CAP, step: 0.05 }}
                  helperText={COPY.capHint(MAX_CAP)}
                  sx={{ maxWidth: 260 }}
                />
              )}
            </Stack>
          </Box>
        )}

        {cfg.mode === "custom" && (
          <Stack spacing={1.25} sx={{ mb: 2 }}>
            <Box>
              <ToggleButtonGroup
                exclusive
                size="small"
                value={cfg.customKind}
                onChange={(_, v: CustomKind | null) => v && set({ customKind: v, customText: CUSTOM_TEMPLATES[v] })}
                aria-label="How you describe it"
              >
                {(Object.keys(COPY.kinds) as CustomKind[]).map((k) => (
                  <ToggleButton key={k} value={k} data-testid={`rl-reward-kind-${k}`} sx={{ textTransform: "none" }}>
                    {COPY.kinds[k]}
                  </ToggleButton>
                ))}
              </ToggleButtonGroup>
              <Typography sx={{ typography: "s3", color: "text.secondary", mt: 0.75 }}>{COPY.kindHints[cfg.customKind]}</Typography>
            </Box>
            <TextField
              multiline
              minRows={cfg.customKind === "python" ? 8 : 4}
              value={cfg.customText}
              onChange={(e) => set({ customText: e.target.value })}
              inputProps={{ "aria-label": "Your reward", style: cfg.customKind === "python" ? { fontFamily: "monospace" } : undefined }}
            />
            {cfg.customKind === "words" && (
              <Box sx={{ display: "grid", gap: 1, gridTemplateColumns: { xs: "1fr", md: "1fr 1fr" } }}>
                <TextField size="small" multiline minRows={2} label={COPY.good} value={cfg.goodExample} onChange={(e) => set({ goodExample: e.target.value })} />
                <TextField size="small" multiline minRows={2} label={COPY.bad} value={cfg.badExample} onChange={(e) => set({ badExample: e.target.value })} />
              </Box>
            )}
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>{COPY.gameable}</Typography>
          </Stack>
        )}

        {problems.length > 0 && cfg.mode !== "strict" && (
          <Alert severity="warning" sx={{ mb: 1.5 }} data-testid="rl-reward-problems">
            {problems.join(" ")}
          </Alert>
        )}
        {justSaved && (
          <Alert severity="success" sx={{ mb: 1.5 }} data-testid="rl-reward-saved">
            {COPY.saved(justSaved, rewardLabel(cfg))}
          </Alert>
        )}

        {(cfg.mode !== "strict" || active) && (
          <Stack direction="row" spacing={1} alignItems="center" sx={{ flexWrap: "wrap", rowGap: 1, mb: 1.5 }}>
            {cfg.mode !== "strict" && (
              <ViewerLock locked={!canEdit} title="You don't have permission to change the reward.">
                <Button size="small" variant="outlined" color="primary" disabled={!canEdit || problems.length > 0} onClick={save} data-testid="rl-reward-save">
                  {COPY.save} {nextVersion}
                </Button>
              </ViewerLock>
            )}
            {active && (
              <Button
                size="small"
                variant="text"
                color="inherit"
                disabled={!canEdit}
                onClick={() => {
                  versions.reset();
                  setCfg(defaultReward());
                  setJustSaved(null);
                }}
              >
                {COPY.reset}
              </Button>
            )}
            <Typography sx={{ typography: "s3", color: "text.tertiary", ml: "auto !important" }} data-testid="rl-reward-versions">
              {COPY.versions}:{" "}
              {[...versions.data.rewards.map((v, i) => `${v.version} · ${v.label}${i === 0 ? " (on)" : ""}`), active ? COPY.v1 : `${COPY.v1} (on)`].join("  ·  ")}
            </Typography>
          </Stack>
        )}

        <Box data-testid="rl-reward-today" sx={{ pt: 1.5, borderTop: "1px solid", borderColor: "divider" }}>
          <Typography sx={{ typography: "s3", color: "text.secondary", mb: 0.5 }}>{COPY.notLive}</Typography>
          <Details what={COPY.todayCode}>
            <CodeBlock code={PARTIAL_SNIPPET} ariaLabel="Copy partial credit snippet" />
            <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 0.75 }}>{COPY.todayWarn}</Typography>
          </Details>
        </Box>
      </Box>
    </Stack>
  );
}
