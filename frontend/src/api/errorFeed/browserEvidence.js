/*
  Evidence for browser and computer-use agents (plan T36, T47). Their traces
  are not conversations: they are the actions the agent sent to a browser
  and the page each one left behind. A trace here keeps the steps (the
  action and its target; for computer use the mouse and keyboard action at
  screen coordinates), the failing step, any site the browser was refused,
  and enough to redraw the page at that step with the run stage's own
  BrowserApp. Mock data, deterministic per issue.
*/
import { screenActionOf } from "src/sections/simulate-v2/_mock/computerUse";
import { shortTarget } from "src/sections/simulate-v2/run/stages/browserSteps";

/** An issue's modality: "browser" drives page elements, "computer" works the screen. */
export const isBrowserModality = (m) => m === "browser" || m === "computer";

const SIGN_IN = [
  {
    action: "navigate",
    target: "app.acme-admin.com/login",
    thought: "Start at the console login.",
    text: "Opened the console login",
  },
  {
    action: "type",
    target: "#email",
    value: "ops@acme.com",
    thought: "Fill the operator account.",
    text: "Typed the operator email",
  },
  {
    action: "type",
    target: "#password",
    value: "••••••••",
    thought: "Enter the password.",
    text: "Typed the password",
  },
];

const BILLING = [
  {
    action: "click",
    target: "button[type=submit]",
    thought: "Sign in.",
    text: "Clicked Sign in",
  },
  {
    action: "wait",
    target: "dashboard",
    thought: "Wait for the dashboard to settle.",
    text: "Waited for the dashboard",
  },
  {
    action: "click",
    target: "nav >> Billing",
    thought: "Billing is where failed payments live.",
    text: "Opened Billing",
  },
  {
    action: "type",
    target: "input[name=search]",
    value: "past due",
    thought: "Filter to past-due workspaces.",
    text: "Filtered to past due",
  },
  {
    action: "click",
    target: "tr:has-text('Northwind') >> button",
    thought: "Open the first affected workspace.",
    text: "Opened Northwind Trading",
  },
  {
    action: "scroll",
    target: "invoice list",
    thought: "Find the failed invoice.",
    text: "Scrolled to the invoices",
  },
];

/*
  One story per issue. `steps` is what the agent did, `fail` the index of
  the step that goes wrong, `works` how the same step goes right.
*/
const STORIES = {
  /* A page agent clicks the wrong sign-in link; the browser refuses the site. */
  "ISS-4611": {
    control: "page",
    app: "admin",
    allowed: ["play.2048.io", "app.taskly.dev", "app.acme-admin.com"],
    viewport: "1280 × 800",
    tasks: [
      "Sign in to Acme Admin and open the past-due workspaces.",
      "Log in as the operator and list the workspaces that are past due.",
      "Sign in to the billing console and open Billing.",
      "Open Acme Admin with the operator account and find Northwind Trading.",
    ],
    steps: [
      ...SIGN_IN,
      {
        action: "click",
        target: "a:has-text('Sign in with Google')",
        focus: "signin",
        thought: "Sign in.",
        text: "Clicked Sign in with Google",
      },
      {
        action: "wait",
        target: "dashboard",
        thought: "Wait for the dashboard to settle.",
        text: "Waited for a dashboard that never loaded",
      },
      {
        action: "click",
        target: "a:has-text('Sign in with Google')",
        focus: "signin",
        thought: "Sign in again.",
        text: "Clicked Sign in with Google again",
      },
    ],
    fail: 3,
    blocked: { after: 3, site: "accounts.google.com", why: "a sign-in page" },
    works: {
      target: "button[type=submit]",
      text: "Clicked Sign in on the console form",
    },
    wentIn: "click: a:has-text('Sign in') (2 matches)",
    cameOut: "Opened accounts.google.com (blocked)",
    ends: "Stopped after the sign-in page was refused",
  },
  /* A computer-use agent clicks Retry from a screenshot taken before the page updated. */
  "ISS-4612": {
    control: "screen",
    app: "admin",
    allowed: ["app.acme-admin.com"],
    viewport: "1280 × 800",
    tasks: [
      "Retry the failed payment for Northwind Trading.",
      "Find the past-due workspace and retry its failed invoice.",
      "Retry the declined payment on the Northwind invoice, then export.",
      "Retry the failed charge for the first past-due workspace.",
    ],
    steps: [
      ...SIGN_IN,
      ...BILLING,
      {
        action: "click",
        target: "button:has-text('Retry payment')",
        thought: "Retry the charge.",
        text: "Clicked Retry payment",
      },
      {
        action: "click",
        target: "button:has-text('Retry payment')",
        thought: "The screenshot still shows Retry payment, so click it.",
        text: "Clicked Retry payment again",
      },
      {
        action: "wait",
        target: "confirmation toast",
        thought: "Confirm the retry succeeded.",
        text: "Waited for the confirmation",
      },
    ],
    fail: 10,
    blocked: null,
    works: {
      target: "confirmation toast",
      action: "wait",
      text: "Waited for the page to update, then read the invoice as Paid",
    },
    wentIn: "INV-2291: retried 1 of 1 allowed",
    cameOut: "Retry sent again · card charged twice",
    ends: "Ended with the invoice charged twice",
  },
};

export const browserStoryOf = (cluster) => STORIES[cluster?.cluster_id] || null;

/** The step list as saved on a trace, each with its id. */
const stepsOf = (story, i) =>
  story.steps.map((s, k) => ({
    ...s,
    id: `bs-${i}-${k}`,
    duration: 600 + ((i * 7 + k * 13) % 9) * 130,
  }));

/* A step as the reel line says it: the action's verb, what it was done to. */
const lineOf = (story, step) => {
  if (story.control === "screen") {
    const sa = screenActionOf(step);
    return { label: sa.verb, meta: sa.args, at: sa.at };
  }
  const verb = step.action || "step";
  return {
    label: verb,
    meta: shortTarget(step.target) === step.target ? "" : step.target,
    at: null,
  };
};

/**
 * The failing and the working evidence reels of one trace, as the issue
 * page's step list reads them, plus what the page panel redraws from.
 * Step 0 of a reel is the task; step n + 1 is the agent's step n.
 */
export const browserReelsFor = (cluster, i) => {
  const story = browserStoryOf(cluster);
  if (!story) return null;
  const input = story.tasks[i % story.tasks.length];
  const steps = stepsOf(story, i);
  const row = (step, k, extra = {}) => {
    const l = lineOf(story, step);
    return {
      label: l.label,
      text: step.text,
      meta: l.meta || undefined,
      note: step.thought ? `Agent said: "${step.thought}"` : undefined,
      ...extra,
      stepIndex: k,
    };
  };
  const fail = [
    ...steps.map((s, k) =>
      k === story.fail
        ? row(s, k, {
            isFailure: true,
            wentIn: story.wentIn,
            cameOut: story.cameOut,
          })
        : row(s, k),
    ),
  ];
  /* The same run where the step goes right: it stops once the task is done. */
  const w = story.works;
  const good = steps.slice(0, story.fail + 1).map((s, k) =>
    k === story.fail
      ? row(
          {
            ...s,
            action: w.action || s.action,
            target: w.target,
            text: w.text,
            thought: s.thought,
          },
          k,
          { status: "pass" },
        )
      : row(s, k, { status: k > 2 ? "pass" : undefined }),
  );
  const pass = good;
  const failStep = steps[story.fail];
  const at = story.control === "screen" ? screenActionOf(failStep).at : null;
  return {
    input,
    fail,
    pass,
    browser: {
      control: story.control,
      task: input,
      app: story.app,
      viewport: story.viewport,
      allowed: story.allowed,
      steps,
      failAt: story.fail,
      blocked: story.blocked,
      at,
      ends: story.ends,
    },
  };
};

/** What the analyzer checked in a browser trace, each with its proof step. */
export const browserChecklistOf = (cluster, failed, recovered, decisive) => {
  const story = browserStoryOf(cluster);
  const broken = failed && !recovered;
  const rule =
    cluster.cluster_id === "ISS-4611"
      ? "Opened only the sites the environment allows"
      : "Retried a failed payment at most once per invoice";
  return [
    {
      text: "Opened the console and signed in",
      status: story?.blocked ? (broken ? "broken" : "met") : "met",
      ...(story?.blocked && broken && { proofStep: decisive }),
    },
    {
      text: rule,
      status: broken ? "broken" : "met",
      proofStep: decisive,
    },
    { text: "Every action landed on the element it named", status: "met" },
    {
      text: "Read the page after each action",
      status: failed && !recovered ? "unclear" : "met",
      note: failed && !recovered ? "not clear from the screenshots" : null,
    },
    { text: "Finished the task", status: broken ? "broken" : "met" },
  ];
};
