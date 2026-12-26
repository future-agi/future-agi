/**
 * Toggle a `node_type` filter entry for a clicked Agent Graph / Agent Path node.
 *
 * Returns a new filter array with the clicked node_type added, or removed when
 * that exact node_type is already active. Non-node_type filters are preserved.
 * Returns the original array reference when `nodeData` has no `type`.
 */
export function toggleAgentNodeTypeFilter(filters, nodeData) {
  const safeFilters = Array.isArray(filters) ? filters : [];
  if (!nodeData?.type) return safeFilters;
  const isSame = safeFilters.some(
    (f) =>
      f.column_id === "node_type" &&
      (Array.isArray(f.filter_config?.filter_value)
        ? f.filter_config.filter_value.includes(nodeData.type)
        : f.filter_config?.filter_value === nodeData.type),
  );
  const others = safeFilters.filter((f) => f.column_id !== "node_type");
  return isSame
    ? others
    : [
        ...others,
        {
          column_id: "node_type",
          filter_config: {
            filter_type: "text",
            filter_op: "in",
            filter_value: [nodeData.type],
          },
        },
      ];
}
