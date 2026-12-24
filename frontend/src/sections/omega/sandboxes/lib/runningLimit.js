/**
 * How many sandboxes can run at once here, and who sets that number: this
 * server, the organization's plan, or the workspace's own setting. A server
 * that does not name who sets it may send one that a start does not keep to.
 * Nothing is known then: no page shows it or turns something off because of it.
 */
const known = (max, by, setters) =>
  Number.isSafeInteger(max) && max >= 1 && setters.includes(by)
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

/** The limit as one sentence, for a person who has not started a form yet. */
export function limitLine({ max, by }) {
  if (by === "plan") return `Your plan allows ${max} at once, ${PLAN_COUNTS}.`;
  return by === "workspace"
    ? `This workspace can run ${max} at once, by its own setting.`
    : `This workspace can run ${max} at once.`;
}
