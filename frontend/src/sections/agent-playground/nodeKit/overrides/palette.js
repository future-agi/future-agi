// Palette facet of the override registry: entries with no NodeTemplate.
import { AGENT_NODE, NODE_TYPES } from "../../utils/constants";

// Slots between the served templates' palette_order values (llm_prompt is 10).
const AGENT_PALETTE_ORDER = 20;

export const PALETTE_OVERRIDES = {
  [NODE_TYPES.AGENT]: { ...AGENT_NODE, order: AGENT_PALETTE_ORDER },
};

/**
 * Server palette cards (already in palette order) with each override entry
 * inserted before the first card that comes after it.
 */
export const withOverridePaletteEntries = (cards = []) => {
  const entries = [...cards];
  Object.values(PALETTE_OVERRIDES).forEach((entry) => {
    const at = entries.findIndex((card) => card.order > entry.order);
    entries.splice(at === -1 ? entries.length : at, 0, entry);
  });
  return entries;
};
