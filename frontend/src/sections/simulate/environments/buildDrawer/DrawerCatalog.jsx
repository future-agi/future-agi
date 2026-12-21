import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import { Box, Button, ButtonBase, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { useConnectedAgents } from "src/api/agents/connectedAgents";
import ContentSkeleton from "src/components/content-skeleton";
import ErrorState from "src/components/error-state";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { resolveContainerImageWorldsEnabled } from "src/config-global";
import ConnectSection from "./ConnectSection";
import DrawerUploadZone from "./forms/DrawerUploadZone";
import { useReadyEnvironments } from "./readyEnvironments";
import {
  BTN_SX,
  OUTLINED_BTN_SX,
  PANEL_SX,
  ROW_BOX_SX,
  T12,
  T13,
  chipSx,
  focusRing,
} from "./drawerStyles";
import { SectionHead } from "./starts/startBits";
import ReadyEnvironmentCard from "./starts/ReadyEnvironmentCard";
import BuildEnvironmentDialog from "src/sections/agent-playground/connected/detail/BuildEnvironmentDialog";
import {
  CONTAINER_IMAGE_ITEM,
  FROM_CODE_ITEM,
  MCP_ITEM,
  worldItem,
} from "./starts/startItems";
import { agentIconOf, agentMetaOf } from "./starts/startUtils";

const AGENTS_LIMIT = 100;

function BuildFromCode({ onOpen }) {
  return (
    <Stack
      component="li"
      aria-label="Build from code"
      direction="row"
      alignItems="center"
      spacing={1.5}
      sx={{
        ...ROW_BOX_SX,
        px: 2,
        py: 1.5,
        flexWrap: { xs: "wrap", sm: "nowrap" },
      }}
    >
      <Iconify
        icon="solar:code-linear"
        width={14}
        sx={{ color: "text.secondary", flexShrink: 0 }}
      />
      <Box flex={1} minWidth={0}>
        <Typography sx={{ ...T13, fontWeight: 500 }}>
          Build from code
        </Typography>
        <Typography sx={{ ...T13, color: "text.secondary" }}>
          Use the CLI, Python or your coding agent. Environments you build this
          way show up here, managed in code.
        </Typography>
      </Box>
      <Button
        size="small"
        variant="outlined"
        onClick={onOpen}
        sx={{ ...OUTLINED_BTN_SX, flexShrink: 0 }}
      >
        Open setup
      </Button>
    </Stack>
  );
}
BuildFromCode.propTypes = { onOpen: PropTypes.func.isRequired };

function FromContainerImage({ onOpen }) {
  return (
    <Stack
      component="li"
      aria-label="From your container image"
      direction="row"
      alignItems="center"
      spacing={1.5}
      sx={{ ...ROW_BOX_SX, px: 2, py: 1.5 }}
    >
      <Iconify
        icon="solar:box-minimalistic-linear"
        width={14}
        sx={{ color: "text.secondary", flexShrink: 0 }}
      />
      <Box flex={1} minWidth={0}>
        <Typography sx={{ ...T13, fontWeight: 500 }}>
          From your container image
        </Typography>
        <Typography sx={{ ...T13, color: "text.secondary" }}>
          A pinned image on a supported runtime. We inspect it, you review what
          we found, and it becomes a private world.
        </Typography>
      </Box>
      <Button
        size="small"
        variant="outlined"
        onClick={onOpen}
        sx={{ ...OUTLINED_BTN_SX, flexShrink: 0 }}
      >
        Inspect an image
      </Button>
    </Stack>
  );
}
FromContainerImage.propTypes = { onOpen: PropTypes.func.isRequired };

function PrebuiltSection({ onPick, onBrowse }) {
  const { worlds, isLoading, error, refetch } = useReadyEnvironments();
  const featured = worlds.slice(0, 3);
  return (
    <Box>
      <SectionHead
        title="Start from a ready environment"
        subtitle="Tables, tools, rules and scenarios, ready made. Use one with your agent, or customize a copy."
        action={
          <Button
            size="small"
            variant="outlined"
            onClick={onBrowse}
            sx={OUTLINED_BTN_SX}
          >
            {worlds.length > 3 ? `Browse all ${worlds.length}` : "Browse all"}
          </Button>
        }
      />
      {isLoading ? (
        <ContentSkeleton variant="panel" label="Loading ready environments" />
      ) : error ? (
        <ErrorState
          title="Couldn't load the ready environments"
          detail={errorMessage(error)}
          onRetry={() => refetch()}
          sx={{ height: "auto", flexGrow: 0, py: 3 }}
        />
      ) : worlds.length === 0 ? (
        <Typography sx={{ typography: "s3", color: "text.secondary" }}>
          No ready environments are published to this workspace yet.
        </Typography>
      ) : (
        <Box
          component="ul"
          sx={{
            listStyle: "none",
            m: 0,
            p: 0,
            display: "grid",
            gap: 1.5,
            gridTemplateColumns: { xs: "1fr", sm: "repeat(3, minmax(0, 1fr))" },
          }}
        >
          {featured.map((w) => (
            <ReadyEnvironmentCard
              key={w.id}
              world={w}
              onOpen={(world, tab) => onPick(worldItem(world, tab))}
            />
          ))}
        </Box>
      )}
    </Box>
  );
}
PrebuiltSection.propTypes = {
  onPick: PropTypes.func.isRequired,
  onBrowse: PropTypes.func.isRequired,
};

const AGENT_TYPES = [
  { id: "all", label: "All types" },
  { id: "voice", label: "Voice", icon: "solar:phone-calling-rounded-linear" },
  { id: "text", label: "Chat", icon: "solar:chat-round-linear" },
];
// Two rows of three before "Show all".
const FIRST_SHOWN = 6;

// One agent: the whole tile opens Build environment for it.
function AgentTile({ agent, onClick }) {
  return (
    <Box component="li" aria-label={agent.name} sx={{ minWidth: 0 }}>
      <ButtonBase
        onClick={onClick}
        aria-label={`Build environment for ${agent.name}`}
        sx={{
          width: "100%",
          minWidth: 0,
          px: 1.5,
          py: 1,
          borderRadius: "6px",
          display: "flex",
          alignItems: "center",
          gap: 1.25,
          textAlign: "left",
          "&:hover": { bgcolor: "action.hover" },
          "&:hover .agent-go, &.Mui-focusVisible .agent-go": { opacity: 1 },
          "&.Mui-focusVisible": focusRing,
        }}
      >
        <Iconify
          icon={agentIconOf(agent)}
          width={14}
          sx={{ color: "text.secondary", flexShrink: 0 }}
        />
        <Box flex={1} minWidth={0}>
          <Typography noWrap sx={{ ...T13, fontWeight: 500 }}>
            {agent.name}
          </Typography>
          <Typography
            noWrap
            sx={{
              ...T12,
              color: "text.secondary",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {agentMetaOf(agent)}
          </Typography>
        </Box>
        <Iconify
          className="agent-go"
          icon="solar:arrow-right-linear"
          width={13}
          sx={{
            color: "text.secondary",
            flexShrink: 0,
            opacity: 0,
            transition: "opacity .12s ease",
          }}
        />
      </ButtonBase>
    </Box>
  );
}
AgentTile.propTypes = {
  agent: PropTypes.object.isRequired,
  onClick: PropTypes.func.isRequired,
};

// The agents already connected. Each opens Build environment for itself.
function YourAgentsSection({ resumeAgentId, onAgentDialog }) {
  const { data, isLoading } = useConnectedAgents({
    page: 0,
    pageSize: AGENTS_LIMIT,
  });
  const agents = data?.items || [];
  const [type, setType] = useState("all");
  const [showAll, setShowAll] = useState(false);
  const [buildFor, setBuildFor] = useState(null);
  const resumed = useRef(false);
  const openFor = (agent) => {
    setBuildFor(agent);
    onAgentDialog?.(agent?.id || null);
  };
  useEffect(() => {
    if (resumed.current || !resumeAgentId || !agents.length) return;
    resumed.current = true;
    const agent = agents.find((a) => a.id === resumeAgentId);
    if (agent) openFor(agent);
  });
  const count = (id) =>
    id === "all"
      ? agents.length
      : agents.filter((a) => a.modality === id).length;
  const ofType =
    type === "all" ? agents : agents.filter((a) => a.modality === type);
  const shown = showAll ? ofType : ofType.slice(0, FIRST_SHOWN);
  const pick = (id) => {
    setType(id);
    setShowAll(false);
  };
  return (
    <Box>
      <SectionHead
        title="Your agents"
        subtitle="Pick one to build its environment. The version to test, how many scenarios to start with and how many worlds run in parallel come next."
      />
      <Box sx={PANEL_SX}>
        <Stack
          direction="row"
          alignItems="center"
          sx={{
            px: 2,
            py: 1.5,
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          <Stack direction="row" spacing={0.75} sx={{ flex: 1, minWidth: 0 }}>
            {AGENT_TYPES.filter((t) => t.id === "all" || count(t.id)).map(
              (t) => (
                <ButtonBase
                  key={t.id}
                  aria-pressed={type === t.id}
                  onClick={() => pick(t.id)}
                  sx={chipSx(type === t.id)}
                >
                  {t.icon && <Iconify icon={t.icon} width={13} />}
                  {t.label}{" "}
                  <Box
                    component="span"
                    sx={{ color: "text.secondary", fontWeight: 400 }}
                  >
                    {count(t.id)}
                  </Box>
                </ButtonBase>
              ),
            )}
          </Stack>
          {ofType.length > FIRST_SHOWN && (
            <Button
              size="small"
              onClick={() => setShowAll((v) => !v)}
              sx={{ ...BTN_SX, color: "text.secondary", flexShrink: 0 }}
            >
              {showAll ? "Show fewer" : `Show all ${ofType.length}`}
            </Button>
          )}
        </Stack>
        {shown.length ? (
          <Box
            component="ul"
            sx={{
              listStyle: "none",
              m: 0,
              p: 1,
              display: "grid",
              gridTemplateColumns: {
                xs: "1fr",
                sm: "repeat(3, minmax(0, 1fr))",
              },
              gap: 0.5,
            }}
          >
            {shown.map((a) => (
              <AgentTile key={a.id} agent={a} onClick={() => openFor(a)} />
            ))}
          </Box>
        ) : (
          <Typography sx={{ ...T13, color: "text.secondary", px: 2, py: 1.5 }}>
            {isLoading ? "Loading agents…" : "No agents connected yet."}
          </Typography>
        )}
      </Box>
      {buildFor && (
        <BuildEnvironmentDialog
          agent={agents.find((a) => a.id === buildFor.id) || buildFor}
          open
          onClose={() => openFor(null)}
        />
      )}
    </Box>
  );
}

/**
 * The Build environment drawer's first screen, as in the design: every way
 * in. `onPick(item)` opens an item's setup; `onBrowseWorlds` every world.
 */
// Ready environments read the release API, so they are live wherever releases are published.
const SHOW_PREBUILT_WORLDS = true;
const SHOW_MCP_WORLD = false;

export default function DrawerCatalog({
  items,
  availabilityNote,
  availabilityHint,
  covered = false,
  onPick,
  onBrowseWorlds,
  resumeAgentId = null,
  onAgentDialog,
}) {
  const showContainerImageWorlds = resolveContainerImageWorldsEnabled();
  return (
    <Stack spacing={4} sx={{ pb: 4 }}>
      <Stack
        component="ul"
        spacing={1.25}
        sx={{ listStyle: "none", m: 0, p: 0 }}
      >
        <BuildFromCode onOpen={() => onPick(FROM_CODE_ITEM)} />
        {showContainerImageWorlds && (
          <FromContainerImage onOpen={() => onPick(CONTAINER_IMAGE_ITEM)} />
        )}
      </Stack>
      {SHOW_PREBUILT_WORLDS && (
        <PrebuiltSection onPick={onPick} onBrowse={onBrowseWorlds} />
      )}
      <ConnectSection
        items={items}
        availabilityNote={availabilityNote}
        availabilityHint={availabilityHint}
        onPick={onPick}
        onPickMcp={SHOW_MCP_WORLD ? () => onPick(MCP_ITEM) : undefined}
        uploadSlot={(slot) => <DrawerUploadZone {...slot} disabled={covered} />}
      />
      <YourAgentsSection
        resumeAgentId={resumeAgentId}
        onAgentDialog={onAgentDialog}
      />
    </Stack>
  );
}
YourAgentsSection.propTypes = {
  resumeAgentId: PropTypes.string,
  onAgentDialog: PropTypes.func,
};

DrawerCatalog.propTypes = {
  items: PropTypes.array,
  availabilityNote: PropTypes.string,
  availabilityHint: PropTypes.string,
  covered: PropTypes.bool,
  onPick: PropTypes.func.isRequired,
  onBrowseWorlds: PropTypes.func.isRequired,
  resumeAgentId: PropTypes.string,
  onAgentDialog: PropTypes.func,
};
