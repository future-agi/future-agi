import { useState } from "react";
import { Box, Button, Stack, ToggleButton, ToggleButtonGroup, Typography } from "@mui/material";

import CodeBlock from "src/components/code-block";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";

import { GradeBadge } from "../components/AttemptView";
import RefusalNotice from "../components/RefusalNotice";
import StageFrame, { Panel, StatusTag } from "../components/StageFrame";
import { useRlAccess } from "../rlApi";
import type { RlCtx } from "../rlContext";
import { SDK_GAP } from "../rlErrors";
import { NOT_SCORED_REASON } from "../rlGrading";
import { CLI_BRIDGE, HANDOFF_TABS, handoffSteps, maskSecret, rlBaseUrl, type HandoffInput, type HandoffStep, type HandoffTabId } from "../rlHandoff";
import { RL_COPY, RL_ZONES } from "../rlTraining.constants";

const COPY = Object.freeze({
  title: "Train",
  values: "The values you need",
  envId: "Environment ID",
  rlAddress: "RL address",
  key: "Trainer key",
  secret: "Trainer secret",
  suite: "Default scenario version",
  noKey: "Make a trainer key in step 5 first.",
  didItWork: "Did it work?",
  waiting: "Waiting for your trainer's first attempt…",
  waitingHint: "This page updates by itself.",
  connected: (task: string, grade: string) => `Connected. First attempt: '${task}', graded ${grade}.`,
  notScored: (reason: string) => `Your first attempt arrived but was not scored: ${reason} This is not a fail.`,
  openAttempt: "Open attempt",
  preview: "Preview: play a sample first attempt",
  gap: "Known SDK gap",
  worksToday: "Works today",
  planned: "Planned for the RL release",
});

export function HandoffBanner({ zone }: { zone: "code" | "back" }) {
  const meta = RL_ZONES[zone];
  const away = zone === "code";
  return (
    <Box
      data-testid={`rl-zone-banner-${zone}`}
      sx={{
        border: "1px",
        borderStyle: away ? "dashed" : "solid",
        borderColor: away ? "text.disabled" : "divider",
        bgcolor: away ? "background.muted" : "background.paper",
        borderRadius: "8px",
        px: 2,
        py: 1.5,
        display: "flex",
        gap: 1.5,
        alignItems: "flex-start",
      }}
    >
      <Iconify icon={away ? "solar:square-transfer-horizontal-linear" : meta.icon} width={18} sx={{ color: "text.primary", mt: "2px" }} />
      <Box sx={{ minWidth: 0 }}>
        <Typography sx={{ typography: "m3" }}>{away ? RL_COPY.handoffTitle : RL_COPY.backTitle}</Typography>
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>{away ? RL_COPY.handoffBody : RL_COPY.backBody}</Typography>
      </Box>
    </Box>
  );
}

function Steps({ steps, numbered = true }: { steps: HandoffStep[]; numbered?: boolean }) {
  return (
    <Stack component="ol" spacing={2} sx={{ m: 0, p: 0, listStyle: "none" }}>
      {steps.map((step, index) => (
        <Stack component="li" key={`${step.title}-${index}`} direction="row" spacing={1.5} sx={{ opacity: step.status === "planned" ? 0.6 : 1 }}>
          {numbered && (
            <Box
              aria-hidden
              sx={{
                width: 20,
                height: 20,
                flexShrink: 0,
                borderRadius: "50%",
                border: 1,
                borderColor: "divider",
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
                typography: "s3",
                color: "text.secondary",
              }}
            >
              {index + 1}
            </Box>
          )}
          <Box sx={{ minWidth: 0, flex: 1 }}>
            {step.title !== step.code && (
              <Typography sx={{ typography: "s1", fontWeight: 500, mb: step.body ? 0 : 0.5 }}>{step.title}</Typography>
            )}
            {step.body && <Typography sx={{ typography: "s3", color: "text.secondary", mb: 0.75 }}>{step.body}</Typography>}
            <CodeBlock code={step.code} copyText={step.copy} ariaLabel={`Copy: ${step.title}`} wrap={step.code.length > 600} />
            {step.hint && <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 0.75 }}>{step.hint}</Typography>}
          </Box>
        </Stack>
      ))}
    </Stack>
  );
}

export default function TrainStage({ ctx, input }: { ctx: RlCtx; input: HandoffInput }) {
  const [tab, setTab] = useState<HandoffTabId>("cli");
  const access = useRlAccess(ctx.dataEnv, ctx.sets);
  const current = HANDOFF_TABS.find((t) => t.id === tab) ?? HANDOFF_TABS[0];
  const steps = handoffSteps(current.id, input);
  const first = access.data.first;

  const value = (label: string, code: string, copy?: string) => (
    <Box>
      <Typography sx={{ typography: "s3", color: "text.tertiary", mb: 0.5 }}>{label}</Typography>
      <CodeBlock code={code} copyText={copy} ariaLabel={`Copy ${label.toLowerCase()}`} />
    </Box>
  );

  let didItWork;
  if (access.error) {
    didItWork = <RefusalNotice code={access.error.code} onAction={ctx.onAction} />;
  } else if (first && first.reward == null) {
    didItWork = (
      <Stack spacing={1} data-testid="rl-first-attempt">
        <StatusBadge role="neutral" variant="badge" label="Arrived, not scored" dot={false} />
        <Typography sx={{ typography: "s1" }}>{COPY.notScored(first.notScored ? NOT_SCORED_REASON[first.notScored] : "")}</Typography>
      </Stack>
    );
  } else if (first) {
    didItWork = (
      <Stack spacing={1} data-testid="rl-first-attempt">
        <StatusBadge role="success" label="Connected" />
        <Typography sx={{ typography: "s1" }}>{COPY.connected(first.task, first.reward === 1 ? "Pass" : "Fail")}</Typography>
        <Stack direction="row" spacing={1} alignItems="center">
          <GradeBadge reward={first.reward} size="sm" />
          <Button size="small" variant="text" onClick={() => ctx.go("results")}>
            {COPY.openAttempt}
          </Button>
        </Stack>
      </Stack>
    );
  } else {
    didItWork = (
      <Stack spacing={1} data-testid="rl-listening">
        <Stack direction="row" spacing={1} alignItems="center">
          <StatusBadge status="running" role="info" variant="dot" label={COPY.waiting} />
        </Stack>
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>{COPY.waitingHint}</Typography>
        <Box>
          <Button size="small" variant="text" onClick={access.playSample}>
            {COPY.preview}
          </Button>
        </Box>
      </Stack>
    );
  }

  return (
    <StageFrame stage="train" title={COPY.title} onNext={ctx.go} onTroubleshoot={ctx.troubleshoot}>
      <HandoffBanner zone="code" />
      <Box sx={{ display: "grid", gap: 1.5, gridTemplateColumns: { xs: "1fr", lg: "minmax(0, 1.7fr) minmax(280px, 1fr)" }, alignItems: "start" }}>
        <Stack spacing={1.5}>
          <Panel title={COPY.values}>
            <Box sx={{ display: "grid", gap: 1.25, gridTemplateColumns: { xs: "1fr", md: "1fr 1fr" } }}>
              {value(COPY.envId, input.envId)}
              {value(COPY.rlAddress, rlBaseUrl(input.host))}
              {input.apiKey ? value(COPY.key, input.apiKey) : null}
              {input.secretKey ? value(COPY.secret, maskSecret(input.secretKey), input.secretKey) : null}
              {input.suiteVersionId ? value(COPY.suite, input.suiteVersionId) : null}
            </Box>
            {!input.apiKey && <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 1 }}>{COPY.noKey}</Typography>}
          </Panel>
          <Panel>
            <Stack spacing={2}>
              <ToggleButtonGroup exclusive size="small" value={current.id} onChange={(_, v: HandoffTabId | null) => v && setTab(v)} aria-label="Train from">
                {HANDOFF_TABS.map((t) => (
                  <ToggleButton key={t.id} value={t.id}>
                    {t.label}
                  </ToggleButton>
                ))}
              </ToggleButtonGroup>
              <Box>
                <StatusTag status={current.status} />
              </Box>
              {current.intro && <Typography sx={{ typography: "s1", color: "text.secondary" }}>{current.intro}</Typography>}
              {current.id === "cli" ? (
                <Stack spacing={2} data-testid="rl-cli-tab">
                  <Typography sx={{ typography: "m3" }}>{COPY.worksToday}</Typography>
                  <Steps steps={steps.filter((s) => s.status === "works")} numbered={false} />
                  <Typography sx={{ typography: "s1", color: "text.secondary" }}>{CLI_BRIDGE}</Typography>
                  <Typography sx={{ typography: "m3" }}>{COPY.planned}</Typography>
                  <Steps steps={steps.filter((s) => s.status !== "works")} numbered={false} />
                </Stack>
              ) : (
                <Steps steps={steps} />
              )}
              {current.id === "python" && (
                <Box>
                  <Typography sx={{ typography: "s3", color: "text.secondary", fontWeight: 500 }}>{COPY.gap}</Typography>
                  <Typography sx={{ typography: "s3", color: "text.secondary" }}>{SDK_GAP}</Typography>
                </Box>
              )}
            </Stack>
          </Panel>
        </Stack>
        <Panel title={COPY.didItWork}>{didItWork}</Panel>
      </Box>
    </StageFrame>
  );
}
