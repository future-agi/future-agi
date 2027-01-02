// presentation.icon / presentation.color are names from a fixed vocabulary;
// the server never sends icon URLs or colour values.

const NODE_ICONS = {
  prompt: "solar:chat-round-line-linear",
  agent: "solar:users-group-rounded-linear",
  branch: "solar:routing-2-linear",
  eval: "solar:checklist-minimalistic-linear",
  code: "solar:code-square-linear",
  http: "solar:global-linear",
  tool: "solar:widget-4-linear",
  data: "solar:database-linear",
  ai: "solar:magic-stick-3-linear",
  generic: "solar:box-linear",
};

const NODE_COLORS = {
  info: "status.info.fg",
  success: "status.success.fg",
  warning: "status.warning.fg",
  danger: "status.danger.fg",
  neutral: "text.secondary",
  ai: "primary.main",
};

const own = (map, key) =>
  typeof key === "string" && Object.prototype.hasOwnProperty.call(map, key);

/** Solar icon name for a vocabulary key; unknown keys get the generic icon. */
export const resolveNodeIcon = (key) =>
  own(NODE_ICONS, key) ? NODE_ICONS[key] : NODE_ICONS.generic;

/** Theme colour path for a colour role; unknown roles are neutral. */
export const resolveNodeColor = (role) =>
  own(NODE_COLORS, role) ? NODE_COLORS[role] : NODE_COLORS.neutral;

export const UNAVAILABLE_ICON = "solar:forbidden-circle-linear";
