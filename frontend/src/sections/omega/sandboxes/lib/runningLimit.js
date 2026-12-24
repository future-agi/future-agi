/**
 * How many sandboxes can run at once here, and who sets that number: this
 * server, the organization's plan, or the workspace's own setting. A server
 * that does not name who sets it may send one that a start does not keep to.
 * Nothing is known then: no page shows it or turns something off because of it.
 * Only a plan can say 0: it allows none.
 */
const known = (max, by, setters) =>
  Number.isSafeInteger(max) &&
  max >= (by === "plan" ? 0 : 1) &&
  setters.includes(by)
    ? { max, by }
    : null;

/** What holds for this workspace now: { max, by }, or null when not known. */
export const runningLimitOf = (caps) =>
  known(caps?.maxActiveSandboxes, caps?.limitedBy, [
    "server",
    "plan",
    "workspace",
  ]);

/** The most the workspace may set for itself: { max, by }, or null. */
export const highestSettingOf = (operator) =>
  known(operator?.maxActivePerWorkspace, operator?.limitedBy, [
    "server",
    "plan",
  ]);

/** What a plan counts: more than the page of one workspace shows. */
export const PLAN_COUNTS = "in all workspaces of your organization together";

export const PLAN_ALLOWS_NONE = "Your plan allows no running sandboxes.";

/** The limit as one sentence, for a person who has not started a form yet. */
export function limitLine({ max, by }) {
  if (max === 0) return PLAN_ALLOWS_NONE;
  if (by === "plan") return `Your plan allows ${max} at once, ${PLAN_COUNTS}.`;
  return by === "workspace"
    ? `This workspace can run ${max} at once, by its own setting.`
    : `This workspace can run ${max} at once.`;
}

/**
 * That the limit is reached. `then` is what to do about it, and is left out
 * where nothing helps: a plan that allows none.
 */
export function limitReached({ max, by }, then) {
  if (max === 0) return PLAN_ALLOWS_NONE;
  const boxes = `${max} running sandbox${max === 1 ? "" : "es"}`;
  const reached =
    by === "plan"
      ? `You are at the limit of your plan: ${boxes}, ${PLAN_COUNTS}.`
      : `This workspace is at its limit of ${boxes}.`;
  return `${reached} ${then}`;
}
