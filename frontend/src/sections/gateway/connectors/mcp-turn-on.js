// While connectors (MCP, in the gateway's own words) are off for the
// organization, connecting an app or saving its OAuth app turns them on: the
// server runs one rule for the key add, the sign-in add and the OAuth app save
// (connector_catalog.mcp_turn_on). The page and its drawer read the
// organization's saved setting (the gateway config the MCP page reads) and
// give the switch one name, "connectors", in every sentence and label here,
// so a change of wording is one line.
//
// While they are off, the page says so once, in its banner, worded for the
// person reading it: an Owner or Admin who can connect here turns connectors
// on by connecting an app (and reads how many saved servers that activates);
// anyone else reads whose connection turns them on. An admin on a deployment
// that does not connect catalog apps reads only the fact (the drawer says why).
// The drawer adds no alert of its own: its Connect or Save button says what it does.
export const CONNECTORS_OFF = "Connectors are off for this organization.";
export const CONNECTORS_OFF_ADMIN = `${CONNECTORS_OFF} Connecting an app turns them on.`;
export const CONNECTORS_OFF_MEMBER = `${CONNECTORS_OFF} They turn on when an Owner or Admin connects an app.`;

export function activatesSaved(count) {
  return `Turning connectors on also activates the ${count} ${count === 1 ? "server" : "servers"} already saved.`;
}

export function connectorsOffText({
  canManage = false,
  canConnect = false,
  saved = 0,
} = {}) {
  if (!canManage) return CONNECTORS_OFF_MEMBER;
  if (!canConnect) return CONNECTORS_OFF;
  return saved > 0
    ? `${CONNECTORS_OFF_ADMIN} ${activatesSaved(saved)}`
    : CONNECTORS_OFF_ADMIN;
}

export const CONNECT_AND_TURN_ON = "Connect and turn on connectors";
export const SAVE_AND_TURN_ON = "Save and turn on connectors";
export const REGISTER_AND_TURN_ON = "Register and turn on connectors";
// While the setting loads, the action waits. When it cannot be read, an
// Owner or Admin (who may turn connectors on) keeps the ordinary label, and
// the line above the action says what that click does if connectors are off:
// a connect on the connect form, a save on the OAuth app panel. No banner
// shows then, so this line is the only one. Anyone else reads nothing about
// the switch, as when the setting is read.
export const MCP_MAY_TURN_ON =
  "If connectors are off for this organization, connecting turns them on.";
export const SAVE_MAY_TURN_ON =
  "If connectors are off for this organization, saving this OAuth app turns them on.";
// The frontend's copy of the server's refusal: shown only when the server
// refuses a turn-on (MCP_TURN_ON_REFUSED_CODE), never drawn in advance. It
// reads as the member's banner line.
export const MCP_TURN_ON_REFUSED_CODE = "connector_mcp_turn_on_not_allowed";
export const MCP_TURN_ON_REFUSED = CONNECTORS_OFF_MEMBER;

// The organization's MCP switch, from a useGatewayConfig read:
// - "loading" until the config is read, and "unread" when the read failed;
// - "off" when `mcp.enabled` is not true (never set, set off, or off with
//   servers saved), with `saved` the servers the turn-on activates (a server
//   whose own `enabled` is false stays off);
// - "on".
export function mcpSwitch(
  { data, isError, isPending } = {},
  { knownActivationOnly = false } = {},
) {
  if (isError) return { state: "unread", saved: 0 };
  if (!data || (knownActivationOnly && isPending))
    return { state: "loading", saved: 0 };
  const mcp = data.mcp && typeof data.mcp === "object" ? data.mcp : {};
  if (mcp.enabled === true) return { state: "on", saved: 0 };
  const servers =
    mcp.servers && typeof mcp.servers === "object"
      ? Object.values(mcp.servers)
      : [];
  return {
    state: "off",
    saved: servers.filter(
      (server) =>
        server &&
        typeof server === "object" &&
        !Array.isArray(server) &&
        (knownActivationOnly
          ? server.enabled === true
          : server.enabled !== false),
    ).length,
  };
}

// Whether a connect form waits for the setting before it may save: only
// while it loads (a failed read does not hold the action).
export function waitsForMCPSwitch(mcp) {
  return !mcp || mcp.state === "loading";
}

// The refusal's own sentence for its code; null for any other error.
export function turnOnRefusal(error) {
  return error?.code === MCP_TURN_ON_REFUSED_CODE ? MCP_TURN_ON_REFUSED : null;
}

const SWITCH_ACTIONS = {
  connect: ["Connect", CONNECT_AND_TURN_ON, MCP_MAY_TURN_ON],
  save_oauth: ["Save OAuth app", SAVE_AND_TURN_ON, SAVE_MAY_TURN_ON],
  register: [
    "Register",
    REGISTER_AND_TURN_ON,
    "If connectors are off for this organization, registering this OAuth app turns them on.",
  ],
  save_key: ["Save key"],
  review_registration: ["Review registration"],
};

export function turnOnAction(action, mcp) {
  const copy = Object.hasOwn(SWITCH_ACTIONS, action)
    ? SWITCH_ACTIONS[action]
    : null;
  if (!copy) return null;
  const [label, offLabel, unread] = copy;
  return {
    label: mcp?.state === "off" && offLabel ? offLabel : label,
    note: mcp?.state === "unread" && unread ? unread : null,
    waiting: Boolean(offLabel) && waitsForMCPSwitch(mcp),
  };
}
