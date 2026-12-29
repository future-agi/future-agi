import {
  BaseEdge,
  EdgeLabelRenderer,
  type Edge,
  type EdgeProps,
} from "@xyflow/react";
import { Box, Typography } from "@mui/material";
import {
  OBSERVED_LABEL_HEIGHT,
  observedOrderEdgePath,
  observedOrderLabel,
  observedOrderLabelWidth,
  type ObservedOrderLabelPlacement,
} from "./observedOrderEdgePath";

// TH-11549: one observed sibling-order transition in the "As it ran" view.
// AgentGraph's buildFlowData builds these edges (type "observedOrder") with a
// ready markerEnd string, a stroke style and { transition_count, is_self_loop }.
// Geometry lives in observedOrderEdgePath.ts so this file exports only the
// component (react-refresh/only-export-components).

export type ObservedOrderEdgeData = {
  transition_count: number;
  is_self_loop: boolean;
  // Set by withObservedOrderLabelPlacements (observedOrderLabelLayout.ts)
  // when the default label spot would cover a node or another label.
  label_placement?: ObservedOrderLabelPlacement;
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
    labelPlacement: data?.label_placement,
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
            data-label-x={labelX}
            data-label-y={labelY}
            sx={{
              position: "absolute",
              transform: `translate(-50%, -50%) translate(${labelX}px, ${labelY}px)`,
              pointerEvents: "none",
              // A fixed size from the same helper the layout pass uses, so
              // the chip drawn is the chip that was checked for overlaps.
              boxSizing: "border-box",
              width: observedOrderLabelWidth(label),
              height: OBSERVED_LABEL_HEIGHT,
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              whiteSpace: "nowrap",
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
