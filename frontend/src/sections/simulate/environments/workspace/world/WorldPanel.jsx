import PropTypes from "prop-types";
import { useContext, useState } from "react";
import { Box, Button, Stack, Tooltip, Typography } from "@mui/material";
import { enqueueSnackbar } from "notistack";
import { QueryClientContext } from "@tanstack/react-query";
import { updateHarnessEnvironmentSurfaceSites } from "src/api/simulate-environments/harnessEnvironments";
import { ConfirmDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import EmptyState from "src/components/empty-state";
import CapabilityGraph from "../overview/CapabilityGraph";
import ConnectOnlyWorld from "./ConnectOnlyWorld";
import ToolsCard from "./ToolsCard";
import ToolDrawer from "./ToolDrawer";
import ToolEditDialog from "./ToolEditDialog";
import { isCodeSource } from "../overview/agentLine";
import WorldCard from "./WorldCard";
import BrowserSitesCard from "./BrowserSitesCard";
import WorldFactsCard from "./WorldFactsCard";
import SourcesSection from "../sources/SourcesSection";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import useContractEdits from "../contract/useContractEdits";
import { Refusal } from "../contract/ContractEditDialog";
import {
  MONO,
  WORLD_COPY,
  WORLD_STRIP_COPY,
  TOOL_DRAWER_COPY,
  hasNoWorld,
  isWritingWorld,
  repoOriginOf,
  toolNamesOf,
  withToolEvidence,
  worldTablesOf,
} from "./world.constants";

const agentLabel = (subject) =>
  subject?.name
    ? [subject.name, subject.active_version].filter(Boolean).join(" ")
    : null;

export default function WorldPanel({
  env,
  envState,
  graphData,
  chat = null,
  locked = false,
  backed = false,
}) {
  const { canEdit } = useSimulationAccess();
  const queryClient = useContext(QueryClientContext);
  const [openTool, setOpenTool] = useState(null);
  const [removing, setRemoving] = useState(null);
  const [editingTool, setEditingTool] = useState(null);
  const edits = useContractEdits({ env, chat, locked });
  const { editable, blockedReason } = edits;
  const startRemove = (tool) => {
    edits.reset();
    setRemoving(tool.tool);
  };
  const startEdit = (tool) => {
    edits.reset();
    setEditingTool(tool);
  };
  const confirmRemove = () =>
    edits.submit(
      { kind: "tool", op: "remove", key: removing },
      {
        onSuccess: () => {
          setRemoving(null);
          setOpenTool(null);
        },
      },
    );
  const confirmEdit = (toolFields) =>
    edits.submit(
      { kind: "tool", op: "edit", key: editingTool.tool, toolFields },
      { onSuccess: () => setEditingTool(null) },
    );
  const toolStatus = Array.isArray(env?.toolStatus) ? env.toolStatus : [];
  const tables = worldTablesOf(env);
  const tools = withToolEvidence(toolStatus, env);
  const noWorld = hasNoWorld(env) && !tables.length;
  const origin = repoOriginOf(env);
  const toolCount = toolStatus.length || toolNamesOf(env).length;
  const answered = toolStatus.filter((t) => t.status === "simulated").length;
  const surfaceCount = toolStatus.filter((t) => t.status === "surface").length;
  const showGraph = Boolean(envState?.agent) || toolCount > 0;
  const drawerTool = tools.find((t) => t.tool === openTool) || null;
  const removal =
    editable && !isCodeSource(env?.source)
      ? { onRemove: startRemove, onEdit: startEdit, blockedReason }
      : null;
  const sources =
    backed && env?.versioning?.enabled ? (
      <SourcesSection key={env.id} env={env} locked={locked} />
    ) : null;
  const onOpenTool = isCodeSource(env?.source)
    ? (tool) =>
        setOpenTool((current) => (current === tool.tool ? null : tool.tool))
    : null;

  if (!noWorld && !tables.length && !toolStatus.length && !showGraph && !env?.worldSurface) {
    return (
      <Box sx={{ p: 2 }}>
        <EmptyState
          icon="solar:global-linear"
          title={WORLD_COPY.empty.title}
          description={WORLD_COPY.empty.description}
        />
        {sources}
      </Box>
    );
  }

  // A connect-only agent with no tools has nothing for the strip to say.
  const hasStrip = toolStatus.length > 0 || !noWorld || Boolean(origin);

  return (
    <Box sx={{ p: 2 }}>
      {env?.worldSurface && (
        <BrowserSitesCard
          surface={env.worldSurface}
          canEdit={canEdit && !locked}
          onSaveSites={
            backed && env?.id
              ? async (sites) => {
                  const res = await updateHarnessEnvironmentSurfaceSites(
                    env.id,
                    {
                      browser_allowed_sites: sites,
                    },
                  );
                  queryClient?.invalidateQueries({
                    queryKey: ["harness-environment", env.id],
                  });
                  enqueueSnackbar("Allowed sites updated", {
                    variant: "success",
                  });
                  return res;
                }
              : null
          }
          onRequestSimulatedSite={
            typeof chat?.send === "function" && !blockedReason
              ? () => chat.send("Add a new simulated website to this environment.")
              : null
          }
        />
      )}
      {hasStrip && (
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.5}
          sx={{ mb: 2, px: 0.5, minHeight: 24, flexWrap: "wrap", rowGap: 0.75 }}
        >
          {toolStatus.length > 0 && (
            <Typography
              sx={{ typography: "s2", color: "text.secondary", minWidth: 0 }}
            >
              {WORLD_STRIP_COPY.summary(
                agentLabel(env?.testSubject),
                toolStatus.length,
                answered,
                { surfaceCount, worldSurface: env?.worldSurface || null },
              )}
            </Typography>
          )}
          <Box flex={1} />
          {!noWorld && (
            <Tooltip arrow title={WORLD_STRIP_COPY.kindTip}>
              <Stack
                direction="row"
                spacing={0.5}
                alignItems="center"
                sx={{ cursor: "default", flexShrink: 0 }}
              >
                <Iconify
                  icon="solar:lock-keyhole-minimalistic-linear"
                  width={13}
                  sx={{ color: "text.tertiary", flexShrink: 0 }}
                />
                <Typography
                  sx={{
                    typography: "s3",
                    fontWeight: 600,
                    color: "text.secondary",
                  }}
                >
                  {WORLD_STRIP_COPY.kind}
                </Typography>
              </Stack>
            </Tooltip>
          )}
          {origin && (
            <Tooltip
              arrow
              title={WORLD_COPY.originTip(origin.repo, origin.ref)}
            >
              <Stack
                direction="row"
                alignItems="center"
                spacing={0.5}
                sx={{ minWidth: 0, cursor: "default" }}
              >
                <Iconify
                  icon="solar:folder-with-files-linear"
                  width={13}
                  sx={{ color: "text.tertiary", flexShrink: 0 }}
                />
                <Typography
                  noWrap
                  sx={{
                    typography: "s3",
                    color: "text.tertiary",
                    fontFamily: MONO,
                  }}
                >
                  {origin.label}
                </Typography>
              </Stack>
            </Tooltip>
          )}
        </Stack>
      )}

      {noWorld && <ConnectOnlyWorld env={env} sx={{ mb: 2 }} />}

      {isWritingWorld(env) && !tables.length && !noWorld && (
        <EmptyState
          icon="solar:global-linear"
          title={WORLD_COPY.writing.title}
          description={WORLD_COPY.writing.description}
          sx={{ mb: 2 }}
        />
      )}

      {showGraph && (
        <Box sx={{ mb: 2 }}>
          <CapabilityGraph env={env} envState={envState} data={graphData} />
        </Box>
      )}

      {sources}

      {tables.length > 0 ? (
        <WorldCard
          tables={tables}
          tools={tools}
          totalRows={env.worldTotalRows}
          openTool={openTool}
          onOpenTool={onOpenTool}
          removal={removal}
          sx={{ mb: 2 }}
        />
      ) : (
        tools.length > 0 && (
          <ToolsCard
            tools={tools}
            openTool={openTool}
            onOpenTool={onOpenTool}
            removal={removal}
            fromDraft={Boolean(env?.contractFromDraft)}
            sx={{ mb: 2 }}
          />
        )
      )}

      {(env?.dataStore || env?.refusalSignature || env?.runtime) && (
        <WorldFactsCard
          dataStore={env.dataStore}
          refusalSignature={env.refusalSignature}
          runtime={env.runtime}
          sx={{ mb: 2 }}
        />
      )}

      <ToolDrawer
        tool={drawerTool}
        onClose={() => setOpenTool(null)}
        onRemove={editable ? startRemove : undefined}
        onEdit={editable ? startEdit : undefined}
        blockedReason={blockedReason}
        codePending={isWritingWorld(env)}
      />

      <ConfirmDialog
        open={Boolean(removing)}
        onClose={() => setRemoving(null)}
        title={removing ? TOOL_DRAWER_COPY.removeTitle(removing) : ""}
        content={
          <Stack spacing={1}>
            <span>{TOOL_DRAWER_COPY.removeContent}</span>
            <Refusal text={edits.error} />
          </Stack>
        }
        action={
          <Button
            variant="contained"
            color="error"
            disabled={edits.pending}
            onClick={confirmRemove}
          >
            {TOOL_DRAWER_COPY.removeConfirm}
          </Button>
        }
      />

      {editingTool && (
        <ToolEditDialog
          tool={editingTool}
          onClose={() => setEditingTool(null)}
          onConfirm={confirmEdit}
          pending={edits.pending}
          error={edits.error}
        />
      )}
    </Box>
  );
}

WorldPanel.propTypes = {
  env: PropTypes.shape({
    worldSurface: PropTypes.object,
    id: PropTypes.string,
    versioning: PropTypes.shape({ enabled: PropTypes.bool }),
    tools: PropTypes.arrayOf(PropTypes.shape({ name: PropTypes.string })),
    toolStatus: PropTypes.arrayOf(PropTypes.object),
    worldTables: PropTypes.arrayOf(PropTypes.object),
    worldTotalRows: PropTypes.number,
    contractFromDraft: PropTypes.bool,
    dataSchemaColumns: PropTypes.object,
    baseEnvironment: PropTypes.oneOfType([
      PropTypes.object,
      PropTypes.array,
      PropTypes.string,
    ]),
    testSubject: PropTypes.shape({
      name: PropTypes.string,
      active_version: PropTypes.string,
    }),
    toolEntrypoints: PropTypes.arrayOf(PropTypes.object),
    dataStore: PropTypes.object,
    refusalSignature: PropTypes.string,
    runtime: PropTypes.object,
    stores: PropTypes.array,
    detailReady: PropTypes.bool,
    source: PropTypes.shape({
      repository: PropTypes.string,
      ref: PropTypes.string,
      commit_sha: PropTypes.string,
    }),
  }).isRequired,
  envState: PropTypes.shape({
    agent: PropTypes.object,
  }),
  graphData: PropTypes.object,
  locked: PropTypes.bool,
  backed: PropTypes.bool,
  chat: PropTypes.shape({
    send: PropTypes.func,
    busy: PropTypes.bool,
    live: PropTypes.bool,
  }),
};
