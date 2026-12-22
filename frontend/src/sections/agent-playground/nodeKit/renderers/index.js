// Run-output renderer registry. presentation.run_output = {
//   ports: { "*": "<renderer>", "<port>": "<renderer>" },
//   summary: "<summary renderer>" | null }
// Unknown port renderer → json; unknown summary renderer → nothing.
import { CollapsedRenderer, JsonRenderer, TextRenderer } from "./builtins";
import EvalResultRenderer from "./EvalResultRenderer";

export const DEFAULT_RENDERER = "json";

const portRenderers = new Map([
  ["json", JsonRenderer],
  ["text", TextRenderer],
  ["collapsed", CollapsedRenderer],
  // Node renderers; a node PR adds one line here.
  ["eval-result", EvalResultRenderer],
]);
const summaryRenderers = new Map();

/** Register a port renderer ({ value, port, Default }). */
export function registerPortRenderer(name, component) {
  if (typeof name === "string" && name && component)
    portRenderers.set(name, component);
}

/** Register a summary renderer ({ outputs, inputs, detail }). */
export function registerSummaryRenderer(name, component) {
  if (typeof name === "string" && name && component)
    summaryRenderers.set(name, component);
}

export function unregisterRenderer(name) {
  if (!["json", "text", "collapsed", "eval-result"].includes(name))
    portRenderers.delete(name);
  summaryRenderers.delete(name);
}

const isObject = (v) => !!v && typeof v === "object" && !Array.isArray(v);

/** Renderer name for one output port ("<port>", then "*", then json). */
export function portRendererName(runOutput, portName) {
  const ports = isObject(runOutput?.ports) ? runOutput.ports : {};
  const pick = (key) =>
    typeof key === "string" && typeof ports[key] === "string"
      ? ports[key]
      : null;
  return pick(portName) ?? pick("*") ?? DEFAULT_RENDERER;
}

/** The port renderer component; unknown names resolve to json. */
export const resolvePortRenderer = (name) =>
  portRenderers.get(name) ?? portRenderers.get(DEFAULT_RENDERER);

/** The summary renderer component, or null when none/unknown. */
export const resolveSummaryRenderer = (runOutput) =>
  typeof runOutput?.summary === "string"
    ? summaryRenderers.get(runOutput.summary) ?? null
    : null;
