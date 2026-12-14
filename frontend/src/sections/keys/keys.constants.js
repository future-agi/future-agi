export const KEY_SWITCH_DENIED =
  "Only organization admins or the key's creator can turn this key on or off.";

const SWITCH_ACTIONS = new Set(["enable", "disable"]);

export const switchLocked = (key, actionType) =>
  SWITCH_ACTIONS.has(actionType) && key?.can_switch === false;

// KEY_NAME_EXISTS is sent as a message, with the same code as other 400s.
export const isDuplicateName = (error) =>
  error?.statusCode === 400 &&
  error.result === "Keys with this already name exists.";
