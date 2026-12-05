import { useState, type ReactNode } from "react";
import { Box, Button, Collapse, Link, Stack, Typography } from "@mui/material";

import Iconify from "src/components/iconify";

import type { CliValues } from "../rlCli";
import { RL_COPY, RL_STAGES, RL_ZONES, type RlStageId } from "../rlTraining.constants";
import { hasCommands, useDoIn } from "../useDoIn";
import TerminalView, { DoInSwitch, StatusTag } from "./CliStrip";

export { StatusTag };

interface StageFrameProps {
  stage: RlStageId;
  title: string;
  body?: ReactNode;
  // A small header aside (a pill, a link). Not a primary button.
  aside?: ReactNode;
  children?: ReactNode;
  onNext?: (stage: RlStageId) => void;
  // The step's own primary button, top right beside the title, where it is seen
  // on arrival. Without one, Next (in the footer) is the primary.
  primary?: ReactNode;
  // Fills this step's Terminal view.
  cli?: CliValues | null;
  onTroubleshoot?: (stage: RlStageId) => void;
  // The step's primary sits in its content (the lock card's own button), so Next stays quiet.
  quietNext?: boolean;
}

/*
  One step of the journey, with the same parts on every step: the user's
  question, one primary button beside the title, the main area, and a
  "Something not working?" link into the troubleshooting drawer. In-app steps
  carry an App / Terminal switch: Terminal swaps the main area for the step's
  commands, so the two ways never crowd one screen. Terminal steps show their
  commands inline. Crossing into another zone says so on the Next button.
*/
export default function StageFrame({ stage, title, body, aside, children, onNext, primary, cli, onTroubleshoot, quietNext = false }: StageFrameProps) {
  const index = RL_STAGES.findIndex((s) => s.id === stage);
  const meta = RL_STAGES[index];
  const next = RL_STAGES[index + 1];
  const crosses = next && next.zone !== meta.zone;
  const [doIn, setDoIn] = useDoIn();
  const inCode = meta.zone === "code";
  const canSwitch = !inCode && hasCommands(stage, cli);
  const terminal = canSwitch && doIn === "terminal";
  // In the Terminal view the step's own button belongs to the App view, so Next leads.
  const shownPrimary = terminal ? null : primary;
  const nextLeads = !shownPrimary && (terminal || !quietNext);
  const nextButton = next && onNext && (
    <Button
      size="small"
      variant={nextLeads ? "contained" : "outlined"}
      color={nextLeads ? "primary" : "inherit"}
      onClick={() => onNext(next.id)}
      endIcon={<Iconify icon="solar:arrow-right-linear" width={14} />}
    >
      {RL_COPY.next(next.label)}
      {crosses ? `, ${RL_ZONES[next.zone].label.toLowerCase()}` : ""}
    </Button>
  );
  return (
    <Stack spacing={2} component="section" aria-labelledby={`rl-stage-title-${stage}`}>
      <Stack direction="row" alignItems="flex-start" justifyContent="space-between" spacing={2}>
        <Box sx={{ minWidth: 0 }}>
          <Typography sx={{ typography: "s3", color: "text.tertiary", mb: 0.25 }}>
            {RL_COPY.stageOf(index + 1, RL_STAGES.length)} · {RL_ZONES[meta.zone].label}
          </Typography>
          <Typography id={`rl-stage-title-${stage}`} component="h2" sx={{ typography: "m1" }}>
            {title}
          </Typography>
          <Typography sx={{ typography: "s1", color: "text.secondary", mt: 0.5, maxWidth: 760 }}>{meta.question}</Typography>
          {body && !terminal && <Box sx={{ typography: "s1", color: "text.secondary", mt: 0.5, maxWidth: 760 }}>{body}</Box>}
        </Box>
        <Stack alignItems="flex-end" spacing={1} sx={{ flexShrink: 0 }}>
          {canSwitch && <DoInSwitch value={doIn} onChange={setDoIn} stage={stage} />}
          {(aside || shownPrimary) && (
            <Stack direction="row" spacing={1} alignItems="center">
              {!terminal && aside}
              {shownPrimary}
            </Stack>
          )}
        </Stack>
      </Stack>
      {terminal && cli ? <TerminalView stage={stage} values={cli} /> : children}
      {inCode && cli && hasCommands(stage, cli) && <TerminalView stage={stage} values={cli} />}
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        spacing={1}
        sx={{ pt: 1, borderTop: "1px solid", borderColor: "divider" }}
      >
        {onTroubleshoot ? (
          <Link
            component="button"
            type="button"
            underline="hover"
            onClick={() => onTroubleshoot(stage)}
            sx={{ typography: "s3", color: "text.secondary" }}
          >
            {RL_COPY.troubleshoot}
          </Link>
        ) : (
          <span />
        )}
        <Stack direction="row" spacing={1}>
          {nextButton}
        </Stack>
      </Stack>
    </Stack>
  );
}

/*
  Secondary detail, closed until asked for: "Show cost and limits". Keeps each
  step to its task and its one button on arrival.
*/
export function Details({ what, children, testId, defaultOpen = false }: { what: string; children: ReactNode; testId?: string; defaultOpen?: boolean }) {
  const [open, setOpen] = useState(defaultOpen);
  return (
    <Box data-testid={testId}>
      <Link
        component="button"
        type="button"
        underline="hover"
        aria-expanded={open}
        onClick={() => setOpen(!open)}
        sx={{ typography: "s1", display: "inline-flex", alignItems: "center", gap: 0.5 }}
      >
        <Iconify icon={open ? "solar:alt-arrow-up-linear" : "solar:alt-arrow-down-linear"} width={14} />
        {open ? RL_COPY.hideDetails(what) : RL_COPY.details(what)}
      </Link>
      <Collapse in={open} unmountOnExit>
        <Box sx={{ pt: 1.5 }}>{children}</Box>
      </Collapse>
    </Box>
  );
}

// A bordered block, the panel every step uses for its parts.
export function Panel({
  title,
  aside,
  children,
  dashed = false,
  testId,
}: {
  title?: ReactNode;
  aside?: ReactNode;
  children: ReactNode;
  dashed?: boolean;
  testId?: string;
}) {
  return (
    <Box
      data-testid={testId}
      sx={{
        border: "1px",
        borderStyle: dashed ? "dashed" : "solid",
        borderColor: dashed ? "text.disabled" : "divider",
        borderRadius: "8px",
        p: 2,
        minWidth: 0,
      }}
    >
      {(title || aside) && (
        <Stack direction="row" alignItems="center" justifyContent="space-between" spacing={1} sx={{ mb: 1.25 }}>
          {title && <Typography sx={{ typography: "m3" }}>{title}</Typography>}
          {aside}
        </Stack>
      )}
      {children}
    </Box>
  );
}
