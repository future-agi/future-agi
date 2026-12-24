// The node-type registry: the served node templates plus the override types.
// `useNodeTypes()` reads the template store, so no caller needs a query client.
import { useMemo } from "react";
import { NODE_TYPES } from "../utils/constants";
import { useNodeTemplateStore } from "./templateStore";
import { isOverrideType } from "./overrides/names";
import { PALETTE_OVERRIDES } from "./overrides/palette";
import { resolveNodeColor, resolveNodeIcon } from "./icons";
import { templateCopy } from "./templateShape";

export const NODE_KINDS = {
  OVERRIDE: "override",
  GENERIC: "generic",
  UNAVAILABLE: "unavailable",
  // Templates not loaded yet: render a neutral card, never "unavailable".
  PENDING: "pending",
};

export const UNAVAILABLE_REASON = "This step type is not available.";

const templateEntry = (template) => {
  let kind = NODE_KINDS.GENERIC;
  if (isOverrideType(template.name)) kind = NODE_KINDS.OVERRIDE;
  else if (!template.availability.editable) kind = NODE_KINDS.UNAVAILABLE;
  return {
    name: template.name,
    kind,
    presentation: template.presentation,
    form: template.form,
    derivesPorts: template.ports.derives_ports === true,
    ...templateCopy(template),
    // Shown on the read-only card and drawer when not editable.
    reason:
      kind === NODE_KINDS.UNAVAILABLE
        ? template.availability.reason || UNAVAILABLE_REASON
        : null,
  };
};

// Override types with no template (agent) come from their palette entry.
const paletteOnlyEntry = (name) => {
  const card = PALETTE_OVERRIDES[name];
  return {
    name,
    kind: NODE_KINDS.OVERRIDE,
    presentation: null,
    form: null,
    derivesPorts: false,
    title: card.title,
    description: card.description,
    iconSrc: card.iconSrc,
    color: card.color,
    reason: null,
  };
};

/**
 * Pure registry builder.
 * byName[name] = { name, kind, presentation, form, derivesPorts, title,
 *                  description, icon | iconSrc, color, reason }
 * `reason` is set only for unavailable entries.
 */
function buildNodeTypes(templates = [], loaded = false) {
  const byName = {};
  templates.forEach((template) => {
    byName[template.name] = templateEntry(template);
  });
  [NODE_TYPES.AGENT].forEach((name) => {
    if (!byName[name]) byName[name] = paletteOnlyEntry(name);
  });
  return { byName, loaded };
}

/**
 * How a node of `type` renders: its registry entry, or an "unavailable" /
 * "pending" stand-in when the template is unknown or not loaded yet.
 */
export function resolveNodeType(types, type) {
  const entry = types?.byName?.[type];
  if (entry) return entry;
  const loaded = !!types?.loaded;
  return {
    name: type,
    kind: loaded ? NODE_KINDS.UNAVAILABLE : NODE_KINDS.PENDING,
    presentation: null,
    form: null,
    derivesPorts: false,
    title: type,
    description: "",
    icon: resolveNodeIcon("generic"),
    color: resolveNodeColor("neutral"),
    reason: loaded ? UNAVAILABLE_REASON : null,
  };
}

/** The registry: `{ byName, loaded }`, re-rendering on refetch. */
export function useNodeTypes() {
  const templates = useNodeTemplateStore((s) => s.templates);
  const loaded = useNodeTemplateStore((s) => s.loaded);
  return useMemo(() => buildNodeTypes(templates, loaded), [templates, loaded]);
}
