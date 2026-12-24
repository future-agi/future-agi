import { useMemo } from "react";
import { NODE_KINDS, resolveNodeType, useNodeTypes } from "./registry";
import { resolveNodeColor, UNAVAILABLE_ICON } from "./icons";

/**
 * The NodeCard shape (title, description, icon, colour) of a node type, for
 * the drawer header, read from the registry entry.
 */
export default function useNodeTypeCard(type) {
  const types = useNodeTypes();
  return useMemo(() => {
    const entry = resolveNodeType(types, type);
    const base = { id: type || "", title: entry.title || type || "Step" };
    if (entry.kind === NODE_KINDS.UNAVAILABLE)
      return {
        ...base,
        description: entry.reason,
        icon: UNAVAILABLE_ICON,
        color: resolveNodeColor("neutral"),
      };
    return {
      ...base,
      description: entry.description,
      color: entry.color,
      ...(entry.iconSrc ? { iconSrc: entry.iconSrc } : { icon: entry.icon }),
    };
  }, [types, type]);
}
