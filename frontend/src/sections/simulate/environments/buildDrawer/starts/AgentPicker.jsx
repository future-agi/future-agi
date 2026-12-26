import PropTypes from "prop-types";
import { useEffect, useRef } from "react";
import { Box, Button, ButtonBase, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { useConnectedAgents } from "src/api/agents/connectedAgents";
import { PANEL_SX, T12, T13, focusRing } from "../drawerStyles";
import { useConnectNewAgent } from "../connectNewAgent";
import SampleTag from "../forms/shared/SampleTag";
import { agentIconOf, agentMetaOf, uiOnlyToast } from "./startUtils";

const AGENTS_LIMIT = 100;

const formatShortDate = (value) => {
  if (!value) return null;
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return null;
  return date.toLocaleDateString("en-US", {
    month: "short",
    day: "numeric",
  });
};

const duplicateAgentMetaOf = (agent) => {
  const base = agentMetaOf(agent);
  const created = formatShortDate(agent.createdAt);
  const shortId = agent.id ? `#${String(agent.id).slice(0, 6)}` : null;
  return [base, created ? `added ${created}` : null, shortId]
    .filter(Boolean)
    .join(" · ");
};

// `meta` replaces the line under the name.
export function AgentRow({
  agent,
  divider,
  selected,
  disabled,
  onClick,
  meta,
}) {
  return (
    <ButtonBase
      role="radio"
      aria-checked={selected}
      aria-label={agent.name}
      disabled={disabled}
      onClick={onClick}
      sx={{
        width: "100%",
        px: 1.5,
        py: 1,
        display: "flex",
        alignItems: "center",
        gap: 1.5,
        textAlign: "left",
        borderTop: divider ? "1px solid" : "none",
        borderColor: "divider",
        bgcolor: selected ? "action.selected" : "transparent",
        "&:hover": { bgcolor: "action.hover" },
        "&.Mui-focusVisible": focusRing,
      }}
    >
      <Iconify
        icon={agentIconOf(agent)}
        width={14}
        sx={{ color: "text.secondary", flexShrink: 0 }}
      />
      <Box flex={1} minWidth={0}>
        <Stack direction="row" alignItems="center" spacing={0.75} minWidth={0}>
          <Typography noWrap sx={{ ...T13, fontWeight: 500, minWidth: 0 }}>
            {agent.name}
          </Typography>
          {agent.sample && <SampleTag />}
        </Stack>
        <Typography
          noWrap
          sx={{
            ...T12,
            color: "text.secondary",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {meta ?? agentMetaOf(agent)}
        </Typography>
      </Box>
      <Iconify
        icon={selected ? "solar:check-circle-bold" : "solar:circle-linear"}
        width={14}
        sx={{
          color: selected ? "primary.main" : "text.disabled",
          flexShrink: 0,
        }}
      />
    </ButtonBase>
  );
}
AgentRow.propTypes = {
  agent: PropTypes.object.isRequired,
  meta: PropTypes.string,
  divider: PropTypes.bool,
  selected: PropTypes.bool,
  disabled: PropTypes.bool,
  onClick: PropTypes.func,
};

/**
 * The connected agents a world source can build for, by modality. In the
 * Build environment drawer the sample agents connected there come first.
 *
 * @param {"voice" | "text" | null} [modality]
 * @param {{ persistedOnly?: boolean }} [options]
 */
export function useWorldAgents(
  modality = null,
  { persistedOnly = false } = {},
) {
  const { data, isLoading } = useConnectedAgents(
    { page: "all", pageSize: AGENTS_LIMIT },
    // A connection in the Agents tab doesn't invalidate this tab's cache.
    persistedOnly ? { refetchOnWindowFocus: "always" } : undefined,
  );
  const samples = useConnectNewAgent()?.samples;
  const all = [
    ...((!persistedOnly && samples) || []),
    ...(data?.items || []),
  ].filter((a) => a.source !== "public_benchmark");
  return {
    agents: modality ? all.filter((a) => a.modality === modality) : all,
    isLoading,
  };
}

/**
 * Pick the connected agent a world source becomes an environment for. A
 * world is for one type of agent, so `modality` ("voice" or "text") limits
 * the agents offered. `agents` comes from useWorldAgents. In the Build
 * environment drawer "Connect a new agent" opens the ways to connect one of
 * that type, and the agent connected is picked; elsewhere it only says it's
 * UI only.
 *
 * @param {{
 *   agents: object[],
 *   isLoading?: boolean,
 *   value?: string | null,
 *   onChange: (id: string) => void,
 *   title?: string,
 *   subtitle?: string | null,
 *   connectHref?: string | null,
 *   onConnect?: (() => void) | null,
 *   modality?: "voice" | "text" | null,
 *   disabled?: boolean,
 * }} props
 */
export default function AgentPicker({
  agents,
  isLoading,
  value,
  onChange,
  title = "Agent",
  subtitle = null,
  connectHref = null,
  onConnect = null,
  modality = null,
  disabled = false,
}) {
  const typeWord = modality === "voice" ? "voice" : modality ? "chat" : null;
  const connectNew = useConnectNewAgent();
  // The connect layer calls back after this picker may have re-rendered.
  const onChangeRef = useRef(onChange);
  useEffect(() => {
    onChangeRef.current = onChange;
  }, [onChange]);
  const connectAgent = () => {
    if (!connectNew) {
      uiOnlyToast("connecting a new agent from here");
      return;
    }
    connectNew.requestConnect({
      modality,
      onConnected: (agent) => onChangeRef.current(agent.id),
    });
  };
  const nameCount = new Map();
  agents.forEach((a) => {
    nameCount.set(a.name, (nameCount.get(a.name) || 0) + 1);
  });
  return (
    <Box>
      <Stack
        direction="row"
        alignItems="baseline"
        spacing={1}
        sx={{ mb: 0.75 }}
      >
        <Typography sx={{ ...T13, fontWeight: 600 }}>{title}</Typography>
        <Typography
          sx={{ ...T12, color: "text.secondary", flex: 1, minWidth: 0 }}
        >
          {subtitle ||
            (typeWord
              ? `Your ${typeWord} agents. This world is for ${typeWord} agents.`
              : "The environment belongs to this agent in Agents.")}
        </Typography>
        <Button
          variant="outlined"
          size="small"
          disabled={disabled}
          {...(connectHref
            ? {
                href: connectHref,
                target: "_blank",
                rel: "noopener noreferrer",
              }
            : { onClick: onConnect || connectAgent })}
          startIcon={<Iconify icon="solar:add-circle-linear" width={13} />}
          sx={{ color: "text.secondary", flexShrink: 0 }}
        >
          {connectHref ? "Connect in Agents (new tab)" : "Connect a new agent"}
        </Button>
      </Stack>
      {agents.length ? (
        <Box
          role="radiogroup"
          aria-label={title}
          sx={{ ...PANEL_SX, maxHeight: 248, overflowY: "auto" }}
        >
          {agents.map((a, i) => (
            <AgentRow
              key={a.id}
              agent={a}
              meta={
                nameCount.get(a.name) > 1 ? duplicateAgentMetaOf(a) : undefined
              }
              divider={i > 0}
              selected={a.id === value}
              disabled={disabled}
              onClick={() => onChange(a.id)}
            />
          ))}
        </Box>
      ) : (
        <Typography
          sx={{
            ...T13,
            color: "text.secondary",
            px: 1.75,
            py: 1.25,
            border: "1px dashed",
            borderColor: "divider",
            borderRadius: "6px",
          }}
        >
          {isLoading
            ? "Loading agents…"
            : typeWord
              ? `No ${typeWord} agents in Agents yet. Connect one to build its environment from this world.`
              : "No agents in Agents yet. Connect one to build its environment from this world."}
        </Typography>
      )}
    </Box>
  );
}
AgentPicker.propTypes = {
  agents: PropTypes.array.isRequired,
  isLoading: PropTypes.bool,
  value: PropTypes.string,
  onChange: PropTypes.func.isRequired,
  title: PropTypes.string,
  subtitle: PropTypes.string,
  connectHref: PropTypes.string,
  onConnect: PropTypes.func,
  modality: PropTypes.oneOf(["voice", "text"]),
  disabled: PropTypes.bool,
};
