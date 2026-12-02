import {
  BaseEdge,
  EdgeLabelRenderer,
  type Edge,
  type EdgeProps,
} from "@xyflow/react";
import { Box, Typography } from "@mui/material";
import {
  observedOrderEdgePath,
  observedOrderLabel,
} from "./observedOrderEdgePath";

// TH-11549: one observed sibling-order transition in the "As it ran" view.
// AgentGraph's buildFlowData builds these edges (type "observedOrder") with a
// ready markerEnd string, a stroke style and { transition_count, is_self_loop }.
// Geometry lives in observedOrderEdgePath.ts so this file exports only the
// component (react-refresh/only-export-components).

export type ObservedOrderEdgeData = {
  transition_count: number;
  is_self_loop: boolean;
};

export type ObservedOrderFlowEdge = Edge<
  ObservedOrderEdgeData,
  "observedOrder"
>;

export default function ObservedOrderEdge({
  id,
  source,
  target,
  sourceX,
  sourceY,
  targetX,
  targetY,
  sourcePosition,
  data,
  markerEnd,
  style,
}: EdgeProps<ObservedOrderFlowEdge>) {
  const isSelfLoop = source === target;
  const transitionCount = data?.transition_count ?? 1;
  const { path, labelX, labelY } = observedOrderEdgePath({
    sourceX,
    sourceY,
    targetX,
    targetY,
    sourcePosition,
    isSelfLoop,
  });
  const label = observedOrderLabel(transitionCount);

  return (
    <>
      <g
        data-testid="observed-order-edge"
        data-source={source}
        data-target={target}
        data-self-loop={String(isSelfLoop)}
        data-transition-count={String(transitionCount)}
      >
        <BaseEdge id={id} path={path} markerEnd={markerEnd} style={style} />
      </g>
      {label ? (
        <EdgeLabelRenderer>
          <Box
            className="nodrag nopan"
            data-testid="observed-order-edge-label"
            data-source={source}
            data-target={target}
            sx={{
              position: "absolute",
              transform: `translate(-50%, -50%) translate(${labelX}px, ${labelY}px)`,
              pointerEvents: "none",
              px: 0.5,
              bgcolor: "background.paper",
              border: "1px solid",
              borderColor: "divider",
              borderRadius: "4px",
            }}
          >
            <Typography
              component="span"
              sx={{
                typography: "s1",
                fontWeight: 500,
                color: "text.primary",
              }}
            >
              {label}
            </Typography>
          </Box>
        </EdgeLabelRenderer>
      ) : null}
    </>
  );
}
