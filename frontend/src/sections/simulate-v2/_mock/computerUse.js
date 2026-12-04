/*
  Computer-use agents (plan T36 + T47): the agent sees the sandbox screen as
  screenshots and answers with mouse and keyboard actions at screen
  coordinates — Claude computer use, OpenAI computer-use. A browser agent
  drives the page through its elements (Playwright, browser-use, Stagehand).
  Both run in the same sandbox browser, on the sites the environment allows
  and on our simulated sites, so the environment is the same; what differs is
  what the agent reads and sends each step.
*/
import { CURSOR, focusOf } from "../run/stages/BrowserApps";
import { isBrowserAgent } from "./rsiModel";

/* Frameworks and hosted platforms that act on the screen, not the page. */
const SCREEN_FRAMEWORKS = new Set(["claude_cu", "openai_cua", "cua"]);
const SCREEN_PROVIDERS = new Set(["anthropic_cu", "openai_cua"]);

/** "screen" — screenshots in, mouse and keyboard out; "page" — page elements. */
export const controlOf = (agent) => {
  const v = agent?.values || {};
  if (v.control === "screen" || v.control === "page") return v.control;
  if (SCREEN_FRAMEWORKS.has(v.framework || agent?.framework)) return "screen";
  if (SCREEN_PROVIDERS.has(v.provider)) return "screen";
  return "page";
};

export const isComputerUseAgent = (agent) =>
  !!agent && isBrowserAgent(agent) && controlOf(agent) === "screen";

/** The agent kind as the Agents list's Type column says it. */
export const browserKindLabel = (agent) =>
  isComputerUseAgent(agent) ? "Computer use" : "Browser";

export const CONTROL = {
  screen: {
    label: "Screen",
    sees: "Screenshots of the sandbox screen",
    sends: "Mouse and keyboard at screen coordinates",
  },
  page: {
    label: "Page",
    sees: "The page and its elements",
    sends: "Clicks and typing on named elements",
  },
};

/* The sandbox screen a computer-use agent is given, in pixels. */
export const SCREEN = { w: 1280, h: 800 };

/**
 * One browser step as the screen action a computer-use agent sent:
 * { verb, args, at: {x, y} | null } — `left_click (412, 318)`,
 * `type "…"`, `key Return`, `scroll down`, `screenshot`.
 */
export const screenActionOf = (step = {}) => {
  const focus = focusOf(step);
  const pos = CURSOR[focus] || null;
  const at = pos
    ? { x: Math.round((pos.x / 100) * SCREEN.w), y: Math.round((pos.y / 100) * SCREEN.h) }
    : null;
  const a = step.action || "";
  if (step.role === "actor") return { verb: "actor", args: step.actorName || "", at: null };
  if (a === "click") return { verb: "left_click", args: at ? `(${at.x}, ${at.y})` : "", at };
  if (a === "type" || a === "fill")
    return { verb: "type", args: `"${step.value || ""}"`, at };
  if (a === "navigate" || a === "goto")
    return { verb: "type", args: `"${String(step.target || "").replace(/^https?:\/\//, "")}" ↵`, at: null };
  if (a === "press" || a === "key") return { verb: "key", args: step.value || step.target || "Return", at: null };
  if (a === "scroll") return { verb: "scroll", args: "down 3", at };
  if (a === "move" || a === "drag" || a === "swipe")
    return { verb: "key", args: step.value || step.target || "ArrowLeft", at: null };
  return { verb: "screenshot", args: "", at: null };
};
