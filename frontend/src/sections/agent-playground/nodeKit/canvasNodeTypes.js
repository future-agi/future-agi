import { useMemo } from "react";
import GenericNode from "./GenericNode";
import { CARD_OVERRIDES } from "./overrides/cards";

/**
 * React Flow `nodeTypes`: the override cards plus GenericNode for every other
 * type present on the canvas (React Flow type = template name). GenericNode
 * shows the "Unavailable" card for unknown or disabled templates. The map
 * only changes when a new type appears, so React Flow does not remount nodes.
 */
export function useCanvasNodeTypes(nodes) {
  const extraTypes = useMemo(() => {
    const names = new Set();
    (nodes || []).forEach((n) => {
      if (n?.type && !CARD_OVERRIDES[n.type]) names.add(n.type);
    });
    return [...names].sort().join("\n");
  }, [nodes]);

  return useMemo(() => {
    const map = { ...CARD_OVERRIDES };
    extraTypes
      .split("\n")
      .filter(Boolean)
      .forEach((name) => {
        if (!map[name]) map[name] = GenericNode;
      });
    return map;
  }, [extraTypes]);
}
