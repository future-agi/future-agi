import { useState, type ReactNode } from "react";
import { Box, Button, Link, Stack, Tooltip, Typography } from "@mui/material";

import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import ViewerLock from "src/sections/simulate/environments/components/ViewerLock";
import AgentMoveBanner from "src/sections/simulate/environments/workspace/AgentMoveBanner";
import ConnectAgentDrawer from "src/sections/simulate/environments/workspace/agents/ConnectAgentDrawer";
import { AGENT_VERSIONS_PARAM } from "src/sections/simulate/environments/workspace/helpers/useWorkspaceTab";
import { agentLineOf } from "src/sections/simulate/environments/workspace/overview/agentLine";
import { sourceLabel } from "src/sections/simulate/environments/workspace/overview/overview.constants";

import RefusalNotice from "../components/RefusalNotice";
import StageFrame, { Panel } from "../components/StageFrame";
import type { RlCtx } from "../rlContext";
import { rlError } from "../rlErrors";
import { skippedOnWholeAgent, type Fit } from "../rlRoute";
import { RL_COPY, RL_NEEDS, RL_ROUTES, type RlRoute } from "../rlTraining.constants";

const COPY = Object.freeze({
  title: "Bring your agent",
  agentCard: "The agent in this environment",
  agent: "Agent",
  none: "None. This environment is a practice world with no agent of yours in it.",
  cameFrom: "Where it came from",
  channel: "Channel",
  tools: "Tools it can use here",
  seeTools: "See all tools",
  changeVersion: "Change agent version",
  connect: "Connect an agent",
  choose: "Choose how to connect",
  recommended: "Recommended",
  unknown: "We check this when you make your trainer key.",
  needs: "What you need on your side",
  modelNote:
    "We pass your model's answers through untouched. We do not store token IDs or log-probabilities. Your model server must keep them.",
  use: "Use this way to connect",
  copy: "Copy this environment without the agent",
  copyOff: "Copying an environment is switched off in the app for now.",
  skipped: (n: number, m: number) =>
    `${n} of ${m} scenarios use extra people or start from an event. They are skipped on this way to connect.`,
  showThem: "Show them in Scenarios",
  doneLine: "Next: try one task with this setup.",
  yourMachine: "Your machine",
  futureAgi: "Future AGI",
});

// One picture per way to connect: what sits on your side, what sits on ours.
function RoutePicture({ route }: { route: RlRoute }) {
  const r = RL_ROUTES[route];
  const side = (title: string, items: string[]) => (
    <Box sx={{ flex: 1, minWidth: 0, border: "1px dashed", borderColor: "divider", borderRadius: "6px", px: 1, py: 0.75 }}>
      <Typography sx={{ typography: "s3", color: "text.tertiary" }}>{title}</Typography>
      <Typography sx={{ typography: "s3", color: "text.secondary" }}>{items.join(" · ")}</Typography>
    </Box>
  );
  return (
    <Stack direction="row" spacing={1} alignItems="center" aria-hidden sx={{ mt: 1 }}>
      {side(COPY.yourMachine, r.yours)}
      <Iconify icon="solar:transfer-horizontal-linear" width={16} sx={{ color: "text.tertiary", flexShrink: 0 }} />
      {side(COPY.futureAgi, r.ours)}
    </Stack>
  );
}

function RouteCard({
  id,
  fit,
  selected,
  recommended,
  refusal,
  onSelect,
}: {
  id: RlRoute;
  fit: Fit;
  selected: boolean;
  recommended: boolean;
  refusal?: string;
  onSelect: () => void;
}) {
  const route = RL_ROUTES[id];
  const refused = fit === "no";
  const entry = rlError(refusal);
  return (
    <Box
      component="button"
      type="button"
      role="radio"
      aria-checked={selected}
      aria-disabled={refused}
      data-testid={`rl-route-${id}`}
      onClick={refused ? undefined : onSelect}
      sx={{
        all: "unset",
        boxSizing: "border-box",
        cursor: refused ? "default" : "pointer",
        border: "1px solid",
        borderColor: selected ? "primary.main" : "divider",
        bgcolor: selected ? "action.selected" : "background.paper",
        borderRadius: "8px",
        p: 1.75,
        display: "block",
        "&:hover": refused ? undefined : { bgcolor: selected ? "action.selected" : "action.hover" },
        "&:focus-visible": { outline: "2px solid", outlineColor: "primary.main", outlineOffset: 2 },
      }}
    >
      <Stack direction="row" spacing={1} alignItems="center" sx={{ mb: 0.75 }}>
        <Iconify icon={route.icon} width={18} sx={{ color: selected ? "primary.main" : "text.secondary" }} />
        <Typography sx={{ typography: "s1", fontWeight: 600, color: refused ? "text.secondary" : "text.primary" }}>{route.label}</Typography>
        {recommended && !refused && <StatusBadge role="info" size="sm" label={COPY.recommended} />}
        {selected && <Iconify icon="solar:check-circle-bold" width={16} sx={{ color: "primary.main", ml: "auto !important" }} />}
      </Stack>
      <Typography sx={{ typography: "s1", color: "text.secondary" }}>{route.body}</Typography>
      <RoutePicture route={id} />
      {refused && entry && (
        <Typography sx={{ typography: "s3", color: "text.secondary", mt: 1 }} data-testid={`rl-route-refused-${id}`}>
          Not here: {entry.title}. {entry.body}{" "}
          <Box component="code" sx={{ fontFamily: "monospace", color: "text.tertiary" }}>
            {refusal}
          </Box>
        </Typography>
      )}
      {fit === "unknown" && <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 1 }}>{COPY.unknown}</Typography>}
    </Box>
  );
}

export default function AgentStage({ ctx }: { ctx: RlCtx }) {
  const { env, fit, journey } = ctx;
  const [connectOpen, setConnectOpen] = useState(false);
  const [picked, setPicked] = useState<RlRoute | null>(journey.route);
  const route = picked && (picked === "whole_agent" ? fit.wholeAgent : fit.modelOnly) !== "no" ? picked : ctx.route;
  const subject = env.testSubject ?? null;
  const line = agentLineOf({ subject, source: env.source, connector: env.connector, policy: null, noWorld: null });
  const repo = sourceLabel(env.source);
  const commit = env.source?.commit_sha ? String(env.source.commit_sha).slice(0, 7) : null;
  const tools = env.tools ?? [];
  const skipped = route === "whole_agent" ? skippedOnWholeAgent(ctx.scenarios) : 0;
  const confirmed = journey.routeConfirmed && journey.route === route;

  const use = () => {
    if (!route) return;
    journey.set({ route, routeConfirmed: true });
    ctx.go("try");
  };

  if (fit.kind === "voice") {
    return (
      <StageFrame stage="agent" title={COPY.title} onTroubleshoot={ctx.troubleshoot}>
        <RefusalNotice code="environment_not_chat" onAction={ctx.onAction} severity="info" />
      </StageFrame>
    );
  }

  const fact = (label: string, value: ReactNode) => (
    <Box sx={{ display: "grid", gridTemplateColumns: { xs: "1fr", sm: "180px minmax(0, 1fr)" }, gap: 1, py: 0.5 }}>
      <Typography sx={{ typography: "s3", color: "text.tertiary" }}>{label}</Typography>
      <Box sx={{ typography: "s1", minWidth: 0 }}>{value}</Box>
    </Box>
  );

  return (
    <StageFrame
      stage="agent"
      title={COPY.title}
      cli={ctx.cli}
      onTroubleshoot={ctx.troubleshoot}
      primary={
        <ViewerLock locked={!ctx.canEdit} title={RL_COPY.viewer("change the way to connect")}>
          <Button size="small" variant="contained" color="primary" disabled={!route || !ctx.canEdit} onClick={use} endIcon={<Iconify icon="solar:arrow-right-linear" width={14} />}>
            {COPY.use}
          </Button>
        </ViewerLock>
      }
    >
      {env.versioning?.enabled && (
        <AgentMoveBanner env={env} onOpenAgentVersions={() => ctx.onGo?.("overview", { [AGENT_VERSIONS_PARAM]: "open" })} />
      )}

      <Panel title={COPY.agentCard} testId="rl-agent-card">
        {fact(
          COPY.agent,
          subject ? (
            <span>
              {subject.name || "Agent"}
              {subject.active_version ? ` · ${subject.active_version}` : ""}
            </span>
          ) : (
            <Typography sx={{ typography: "s1", color: "text.secondary" }}>{COPY.none}</Typography>
          ),
        )}
        {subject &&
          fact(
            COPY.cameFrom,
            <span data-testid="rl-agent-source">
              {[line.label, repo && repo !== line.label ? repo : null, commit].filter(Boolean).join(" · ") || "Not recorded"}
            </span>,
          )}
        {fact(COPY.channel, String(env.surface ?? "").toLowerCase() === "voice" ? "Voice" : "Chat")}
        {fact(
          COPY.tools,
          tools.length ? (
            <span>
              {tools.length}: {tools.slice(0, 6).map((t) => t.name).join(", ")}
              {tools.length > 6 ? "…" : ""}{" "}
              <Link component="button" type="button" underline="hover" onClick={() => ctx.onGo?.("world")} sx={{ typography: "s1" }}>
                {COPY.seeTools}
              </Link>
            </span>
          ) : (
            <Typography sx={{ typography: "s1", color: "text.tertiary" }}>None listed yet</Typography>
          ),
        )}
        <Stack direction="row" spacing={1} sx={{ mt: 1.25 }}>
          {subject ? (
            <Button size="small" variant="outlined" color="inherit" onClick={() => ctx.onGo?.("overview", { [AGENT_VERSIONS_PARAM]: "open" })}>
              {COPY.changeVersion}
            </Button>
          ) : (
            <ViewerLock locked={!ctx.canEdit} title={RL_COPY.viewer("connect an agent")}>
              <Button size="small" variant="outlined" color="inherit" disabled={!ctx.canEdit} onClick={() => setConnectOpen(true)}>
                {COPY.connect}
              </Button>
            </ViewerLock>
          )}
        </Stack>
      </Panel>

      <Box>
        <Typography sx={{ typography: "m3", mb: 0.5 }}>{COPY.choose}</Typography>
        <Typography sx={{ typography: "s1", color: "text.secondary", mb: 1.25 }}>{fit.note}</Typography>
        <Box role="radiogroup" aria-label={COPY.choose} sx={{ display: "grid", gap: 1.5, gridTemplateColumns: { xs: "1fr", md: "1fr 1fr" } }}>
          {(["whole_agent", "model_only"] as RlRoute[]).map((id) => (
            <RouteCard
              key={id}
              id={id}
              fit={id === "whole_agent" ? fit.wholeAgent : fit.modelOnly}
              selected={route === id}
              recommended={fit.recommended === id}
              refusal={fit.refusal[id]}
              onSelect={() => setPicked(id)}
            />
          ))}
        </Box>
        {fit.offerCopy && (
          <Stack direction="row" spacing={1} alignItems="center" sx={{ mt: 1.25 }}>
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              Want to train the whole agent instead?
            </Typography>
            {/* The app's Fork action is switched off (ForkMenu), so this says so instead of pretending. */}
            <Tooltip arrow title={COPY.copyOff}>
              <span>
                <Button size="small" variant="text" disabled>
                  {COPY.copy}
                </Button>
              </span>
            </Tooltip>
          </Stack>
        )}
      </Box>

      {route && (
        <Panel title={COPY.needs}>
          <Stack component="ul" spacing={0.5} sx={{ m: 0, pl: 2.25 }}>
            {RL_NEEDS[route].map((n) => (
              <Typography component="li" key={n} sx={{ typography: "s1" }}>
                {n}
              </Typography>
            ))}
          </Stack>
          {route === "model_only" && <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 1 }}>{COPY.modelNote}</Typography>}
          {skipped > 0 && (
            <Typography sx={{ typography: "s3", color: "text.secondary", mt: 1 }} data-testid="rl-actors-skipped">
              {COPY.skipped(skipped, ctx.scenarios.length)}{" "}
              <Link component="button" type="button" underline="hover" onClick={() => ctx.onGo?.("scenarios")} sx={{ typography: "s3" }}>
                {COPY.showThem}
              </Link>
            </Typography>
          )}
        </Panel>
      )}

      {confirmed && <Typography sx={{ typography: "s1", color: "text.secondary" }}>{COPY.doneLine}</Typography>}

      {connectOpen && (
        <ConnectAgentDrawer
          open
          env={{ agentType: env.surface === "voice" ? "voice" : "text" }}
          onClose={() => setConnectOpen(false)}
          onPick={() => setConnectOpen(false)}
        />
      )}
    </StageFrame>
  );
}
