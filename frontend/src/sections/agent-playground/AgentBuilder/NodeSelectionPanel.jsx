import { Box, Skeleton, Stack, Typography } from "@mui/material";
import PropTypes from "prop-types";
import React, { useCallback, useMemo, useState } from "react";
import { useReactFlow } from "@xyflow/react";
import { NODE_TYPES } from "../utils/constants";
import { useGetNodeTemplates } from "src/api/agent-playground/agent-playground";
import NodeCard from "../components/NodeCard";
import AgentNodeSetupDialog from "../components/AgentNodeSetupDialog";
import useAddNodeOptimistic from "./hooks/useAddNodeOptimistic";
import useAgentNodeInsertGuard from "../hooks/useAgentNodeInsertGuard";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import { withOverridePaletteEntries } from "../nodeKit/overrides/palette";

const matchesSearch = (node, query) =>
  [node.title, node.description].some((text) =>
    (text ?? "").toLowerCase().includes(query),
  );

const NodeCardSkeleton = () => (
  <Box sx={{ borderRadius: 1, padding: 0.5, width: "220px" }}>
    <Stack direction="row" spacing={1.5} alignItems="flex-start">
      <Skeleton
        variant="rounded"
        width={28}
        height={28}
        sx={{ flexShrink: 0 }}
      />
      <Stack sx={{ flex: 1 }} gap={0.5}>
        <Skeleton variant="text" width="60%" height={18} />
        <Skeleton variant="text" width="90%" height={16} />
      </Stack>
    </Stack>
  </Box>
);

export default function NodeSelectionPanel({ width, disabled = false }) {
  const { addNode } = useAddNodeOptimistic();
  const { setCenter, getZoom } = useReactFlow();
  const { guardNodeInsert, isAgentInsertReady, setupDialogProps } =
    useAgentNodeInsertGuard();

  // The Agent node is always listed (TH-4549). Whether it can be inserted
  // right now is decided per click by useAgentNodeInsertGuard.
  // Refetched on every builder mount so an availability change shows soon.
  const { data: templateNodes = [], isLoading } = useGetNodeTemplates({
    refetchOnMount: "always",
  });
  const [search, setSearch] = useState("");
  const paletteNodes = useMemo(() => {
    const nodes = withOverridePaletteEntries(templateNodes);
    const query = search.trim().toLowerCase();
    return query ? nodes.filter((node) => matchesSearch(node, query)) : nodes;
  }, [templateNodes, search]);

  const insertNode = useCallback(
    async (node) => {
      const result = await addNode({
        type: node.id,
        position: undefined,
        node_template_id: node.node_template_id,
      });
      if (result?.position) {
        setCenter(result.position.x + 300, result.position.y, {
          duration: 800,
          zoom: getZoom(),
        });
      }
    },
    [addNode, setCenter, getZoom],
  );

  const handleNodeClick = useCallback(
    (node) => {
      if (disabled) return;
      guardNodeInsert(node.id, () => insertNode(node));
    },
    [disabled, guardNodeInsert, insertNode],
  );

  // Cards are divs, so keyboard users get Enter and Space wired by hand; both
  // go through the same click path (and the same Agent guard).
  const handleNodeKeyDown = useCallback(
    (event, node) => {
      if (event.key !== "Enter" && event.key !== " ") return;
      event.preventDefault();
      handleNodeClick(node);
    },
    [handleNodeClick],
  );

  // Dragging onto the canvas bypasses the click guard, so the Agent card is
  // only draggable while an eligible agent exists; otherwise clicking it
  // opens the setup dialog instead of inserting an unusable node.
  const isDraggable = useCallback(
    (node) => !disabled && (node.id !== NODE_TYPES.AGENT || isAgentInsertReady),
    [disabled, isAgentInsertReady],
  );

  const handleDragStart = useCallback(
    (event, node) => {
      if (!isDraggable(node)) {
        event.preventDefault();
        return;
      }
      event.dataTransfer.setData("application/reactflow", node.id);
      if (node.node_template_id) {
        event.dataTransfer.setData(
          "application/node-template-id",
          node.node_template_id,
        );
      }
      event.dataTransfer.effectAllowed = "move";
    },
    [isDraggable],
  );

  return (
    <Box
      sx={{
        width,
        height: "100%",
        backgroundColor: "background.paper",
        borderRight: "1px solid",
        borderColor: "divider",
        position: "absolute",
        left: 0,
        top: 0,
        bottom: 0,
        p: 2,
        overflowY: "auto",
        overflowX: "hidden",
        ...(disabled && {
          opacity: 0.5,
          pointerEvents: "none",
        }),
      }}
    >
      <Stack spacing={1}>
        <FormSearchField
          placeholder="Search node"
          searchQuery={search}
          onChange={(e) => setSearch(e.target.value)}
          fullWidth
          inputProps={{ "aria-label": "Search node" }}
        />
        {isLoading ? (
          <>
            <NodeCardSkeleton />
            <NodeCardSkeleton />
          </>
        ) : (
          paletteNodes.map((node) => (
            <Box
              key={node.id}
              data-testid={`sidebar-node-${node.id}`}
              role="button"
              tabIndex={disabled ? -1 : 0}
              aria-disabled={disabled || undefined}
              onClick={() => handleNodeClick(node)}
              onKeyDown={(e) => handleNodeKeyDown(e, node)}
              onDragStart={(e) => handleDragStart(e, node)}
              draggable={isDraggable(node)}
              sx={{
                borderRadius: "4px",
                overflow: "hidden",
                cursor: disabled ? "not-allowed" : "pointer",
                "&:hover": {
                  backgroundColor: "action.hover",
                },
              }}
            >
              <NodeCard node={node} showExpandIcon={false} />
            </Box>
          ))
        )}
        {!isLoading && paletteNodes.length === 0 && (
          <Typography
            typography="s2"
            color="text.secondary"
            sx={{ px: 0.5, pt: 0.5 }}
          >
            No nodes match
          </Typography>
        )}
      </Stack>
      <AgentNodeSetupDialog {...setupDialogProps} />
    </Box>
  );
}

NodeSelectionPanel.propTypes = {
  width: PropTypes.oneOfType([PropTypes.number, PropTypes.string]).isRequired,
  disabled: PropTypes.bool,
};
