import { paths } from "src/routes/paths";

// A Console entry whose page lives in Future AGI, not in the Console:
//
//   child -> parent  embed.host-page  {version: 1, target}
//
// The host opens its own page for target in its top window and sends no
// answer. A message with a field outside its list, a wrong version or an
// unknown target is no message. Display navigation only: the page opened does
// its own checks. The Console publishes the shape in
// omega-embed-1.additions.json.
export const HOST_PAGE_MESSAGE = "embed.host-page";
export const HOST_PAGE_VERSION = 1;

// target -> the Future AGI page it opens. Skills and agent context live in
// the Falcon AI page.
export const HOST_PAGE_PATHS = Object.freeze({
  skills: paths.dashboard.falconAI,
});

// target -> an action this page performs instead of opening a page. logout
// signs the person out the way the account menu does.
export const HOST_PAGE_ACTIONS = Object.freeze(["logout"]);

const FIELDS = ["type", "version", "target"];

const isRecord = (value) =>
  value !== null && typeof value === "object" && !Array.isArray(value);

/** The request as a clean copy, or null when it is not exactly one. */
export function readHostPage(data) {
  if (!isRecord(data) || data.type !== HOST_PAGE_MESSAGE) return null;
  const keys = Object.keys(data).filter((key) => data[key] !== undefined);
  if (keys.length !== FIELDS.length || !FIELDS.every((f) => keys.includes(f)))
    return null;
  if (data.version !== HOST_PAGE_VERSION) return null;
  if (typeof data.target !== "string") return null;
  if (
    !Object.prototype.hasOwnProperty.call(HOST_PAGE_PATHS, data.target) &&
    !HOST_PAGE_ACTIONS.includes(data.target)
  )
    return null;
  return { type: data.type, version: HOST_PAGE_VERSION, target: data.target };
}
