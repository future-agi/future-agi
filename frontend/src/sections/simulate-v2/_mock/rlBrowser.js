/*
  RL access on a browser environment (plan rl.md + T36 + T47). The trainer's
  agent works a sandbox browser, one step at a time: a page agent reads page
  elements and acts on them, a screen agent reads screenshots and sends mouse
  and keyboard actions at screen coordinates. Both run on the environment's
  allowed sites and on our simulated sites, which reset before each session
  and record what changed; the reward checks that state.
*/
import { allowedSitesOf } from "./browserAgents";
import { isBrowserRlEnv } from "./release";
import { SCREEN, isComputerUseAgent, screenActionOf } from "./computerUse";
import { BROWSER_VOCAB, browserAppOf, hashSeed } from "./runStream";
import { siteChangesOf, siteHostOfApp, simSitesOf } from "./simSites";

/** "screen" or "page" for the agent the environment has; null when none is connected. */
export const rlControlOf = (env, envState) => {
  const agent = envState?.agent;
  if (!agent) return null;
  return isComputerUseAgent(agent) ? "screen" : "page";
};

/** The name an agent's runs start with: a web or screen agent on a browser environment. */
export const rlAgentNameOf = (env, envState) =>
  !isBrowserRlEnv(env)
    ? "support-agent"
    : rlControlOf(env, envState) === "screen"
      ? "screen-agent"
      : "web-agent";

const rngOf = (seed) => {
  let a = hashSeed(String(seed));
  return () => {
    a += 0x6d2b79f5;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
};

const OBSERVATION = {
  page: "Page elements + screenshot",
  screen: `Screenshot · ${SCREEN.w} × ${SCREEN.h}`,
};
const ACTIONS = {
  page: "Click, type, navigate on elements",
  screen: "Mouse and keyboard at screen coordinates",
};

/**
 * What a session gets and sends each step, as key-value rows:
 * Observation, Actions, Sites, Reward. Observation and Actions are lists of
 * { kind, text }: one for the connected agent, both when none is connected.
 */
export const rlStepRowsOf = (env, envState) => {
  const control = rlControlOf(env, envState);
  const kinds = control ? [control] : ["page", "screen"];
  const obs = kinds.map((k) => ({ kind: k, text: OBSERVATION[k] }));
  const act = kinds.map((k) => ({ kind: k, text: ACTIONS[k] }));
  const simmed = simSitesOf(env?.templateId || env?.id);
  const allowed = allowedSitesOf(env, envState);
  const sites = [...new Set([...allowed, ...simmed.map((s) => s.host)])];
  return {
    control,
    observation: obs,
    actions: act,
    sites,
    simulated: simmed.length,
    reward: "Sub-goal checks + the site's state at the end",
  };
};

/* ── failures: a site that did not end in the state the checks need ──────── */

const FAILURES = {
  admin: [
    "exports · no file written",
    "accounts · a-014 not updated",
    "Retried the same payment twice",
  ],
  todo: [
    "todo_items · target todo still open",
    "todo_items · wrong todo marked done",
  ],
  game: ["game_states · score below target"],
};

/** The check a failed attempt on a browser environment did not meet. */
export const browserFailureOf = (title, rand) => {
  const list = FAILURES[browserAppOf({ title })];
  return list[Math.floor(rand() * list.length)];
};

/**
 * One attempt as browser steps. Each step is { n, who: "agent", action,
 * target, value?, failing? }; the last is { who: "result", ... } like the
 * chat replay. `app` is the simulated site the attempt ran on and `changes`
 * is what it recorded.
 */
export const browserReplayOf = (env, run, attempt) => {
  const rand = rngOf(`${env?.id}:${run.id}:r:${attempt.id}`);
  const app = browserAppOf({ title: attempt.title });
  const vocab = BROWSER_VOCAB[app];
  const failed = attempt.reward === 0;
  const count = Math.min(vocab.length, 5 + Math.floor(rand() * 4));
  const steps = vocab.slice(0, count).map((v, i) => ({
    n: i + 1,
    who: "agent",
    action: v.action,
    target: v.target,
    ...(v.value && { value: v.value }),
    failing: failed && i === count - 1,
  }));
  if (attempt.status === "Step limit")
    steps.push({
      n: steps.length + 1,
      who: "agent",
      action: "wait",
      target: "page settles",
      failing: false,
    });
  steps.push({
    n: steps.length + 1,
    who: "result",
    text:
      attempt.reward === 1
        ? "Passed"
        : attempt.reward === 0
          ? "Failed"
          : attempt.status === "Cancelled"
            ? "Cancelled"
            : "Grading error",
    failedCheck: failed ? attempt.failure : null,
    reward: attempt.reward,
  });
  const agentSteps = steps.filter((s) => s.who === "agent");
  return {
    steps,
    reward: attempt.reward,
    failedCheck: failed ? attempt.failure : null,
    version: "v1",
    browser: true,
    app,
    host: siteHostOfApp(app),
    changes: siteChangesOf(app, agentSteps),
  };
};

/* One browser step as the agent sent it: `click  nav >> Billing`, or the
   screen action `left_click (412, 318)`. */
export const stepTextOf = (step, control) => {
  if (control === "screen") {
    const a = screenActionOf(step);
    return `${a.verb} ${a.args}`.trim();
  }
  return [step.action, step.target, step.value && `"${step.value}"`]
    .filter(Boolean)
    .join("  ");
};

/** Example call body for the guide: one step in this agent's own terms. */
export const rlCallExampleOf = (control) =>
  control === "screen"
    ? `{"name": "computer", "input": {"action": "left_click", "coordinate": [1126, 96]}}`
    : `{"name": "browser", "input": {"action": "click", "target": "button:has-text('Export')"}}`;

/**
 * What an attempt left behind, for the attempt drawer's Files tab. A chat
 * attempt only talks and calls tools, so it has none. A browser attempt
 * keeps a screenshot of every step, and an admin task that exports data
 * leaves the file it downloaded. [{ name, kind, step, kb }]
 */
export const attemptFilesOf = (env, run, attempt) => {
  if (!attempt || !isBrowserRlEnv(env)) return [];
  const replay = browserReplayOf(env, run, attempt);
  const rand = rngOf(`${env?.id}:${run?.id}:files:${attempt.id}`);
  const agent = replay.steps.filter((st) => st.who === "agent");
  const files = agent.map((st) => ({
    name: `step-${String(st.n).padStart(2, "0")}-${st.action}.png`,
    kind: "Screenshot",
    step: st.n,
    kb: 140 + Math.floor(rand() * 160),
  }));
  if (replay.app === "admin" && attempt.reward === 1 && agent.length)
    files.push({
      name: "billing-export.csv",
      kind: "Downloaded by the agent",
      step: agent[agent.length - 1].n,
      kb: 8 + Math.floor(rand() * 20),
    });
  return files;
};
