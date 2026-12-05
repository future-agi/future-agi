/*
  RL training: a customer trains their own agent or model against an
  environment. Future AGI hosts the practice world and grades every attempt;
  the customer's trainer learns from the grades on the customer's own machines.

  The journey has three zones, and the zone is the answer to "where do I do
  this": in Future AGI, then in the customer's terminal (SDK or CLI), then back
  in Future AGI. Every screen that shows the journey reads RL_STAGES, so the
  rail on the environment tab and the legend on the RL training page agree.

  Words: the screens use the plain word, with the app's own word beside it the
  first time it appears on a screen (RL_GLOSSARY).
*/

export type RlZone = "platform" | "code" | "back";

export type RlStageId =
  | "agent"
  | "try"
  | "split"
  | "grading"
  | "ready"
  | "train"
  | "report"
  | "results"
  | "exam";

export interface RlStage {
  id: RlStageId;
  zone: RlZone;
  label: string;
  // The user's question this step answers.
  question: string;
}

export const RL_ZONES: Record<RlZone, { label: string; hint: string; icon: string }> = Object.freeze({
  platform: {
    label: "In Future AGI",
    hint: "Set up here. No code.",
    icon: "solar:monitor-linear",
  },
  code: {
    label: "In your terminal",
    hint: "Your trainer runs on your machines, with our SDK or CLI.",
    icon: "solar:code-square-linear",
  },
  back: {
    label: "Back in Future AGI",
    hint: "Every attempt shows up here on its own.",
    icon: "solar:chart-2-linear",
  },
});

export const RL_STAGES: readonly RlStage[] = Object.freeze([
  {
    id: "agent",
    zone: "platform",
    label: "Bring your agent",
    question: "Which AI is going to learn here, and how does it reach this environment?",
  },
  {
    id: "try",
    zone: "platform",
    label: "Try a task",
    question: "What does one attempt look like, who plays it, what does it cost, and how is it graded?",
  },
  {
    id: "split",
    zone: "platform",
    label: "Split and lock",
    question: "Which scenarios will your AI practise on, which are kept back as the exam, and is that a fair exam?",
  },
  {
    id: "grading",
    zone: "platform",
    label: "How grading works",
    question: "When your AI finishes a task, exactly how is the grade decided?",
  },
  {
    id: "ready",
    zone: "platform",
    label: "Get ready to train",
    question: "What do you need in hand before you open your terminal, and what will this cost?",
  },
  {
    id: "train",
    zone: "code",
    label: "Train",
    question: "What exactly do you type, and how do you know it worked?",
  },
  {
    id: "report",
    zone: "code",
    label: "Report back",
    question: "Do you have to upload anything? What do you get for each extra thing you send?",
  },
  {
    id: "results",
    zone: "back",
    label: "Results",
    question: "Is your AI learning? Where do you look at one attempt?",
  },
  {
    id: "exam",
    zone: "back",
    label: "Exam and ship",
    question: "Is the trained AI really better on tasks it never saw? Should you ship it?",
  },
]);

export const stageMeta = (id: RlStageId) => RL_STAGES.find((s) => s.id === id) as RlStage;

// The plain word, the app's word and the engineer's word for each idea.
export const RL_GLOSSARY = Object.freeze([
  { plain: "Task", app: "Scenario", engineer: "Task" },
  { plain: "Pass rule", app: "Sub-goal", engineer: "Sub-goal" },
  { plain: "Practice tasks", app: "Train split", engineer: "Train" },
  { plain: "Exam tasks", app: "Test split", engineer: "Test" },
  { plain: "Attempt", app: "Trial, call", engineer: "Episode" },
  { plain: "Grade", app: "Result", engineer: "Reward" },
  { plain: "Not scored", app: "Not measured", engineer: "Null reward" },
]);

export type RlRoute = "whole_agent" | "model_only";

export const RL_ROUTES: Record<
  RlRoute,
  { id: RlRoute; label: string; body: string; icon: string; yours: string[]; ours: string[] }
> = Object.freeze({
  whole_agent: {
    id: "whole_agent",
    label: "My agent runs on my side",
    body: "Your agent stays in your code. For each task it reads the customer's message from us, calls this environment's tools through us, and we grade the result. Your trainer updates the model inside your agent.",
    icon: "solar:user-speak-rounded-linear",
    yours: ["Your agent", "Your trainer"],
    ours: ["Environment", "Simulated customer", "Grader"],
  },
  model_only: {
    id: "model_only",
    label: "Future AGI runs my agent, I host the model",
    body: "We run your agent's code in a private copy of the environment. Every time it asks its model for an answer, the question goes to the model server your trainer hosts. You get each attempt's grade back.",
    icon: "solar:cpu-bolt-linear",
    yours: ["Model server", "Your trainer"],
    ours: ["Your agent", "Environment", "Grader"],
  },
});

// What each way to connect needs on the customer's side.
export const RL_NEEDS: Record<RlRoute, string[]> = Object.freeze({
  whole_agent: [
    "Python 3.10 or newer",
    "The trainer SDK",
    "A trainer key (step 5)",
    "An agent that can call tools given as a list (OpenAI, Anthropic or MCP format)",
  ],
  model_only: [
    "A model server with a public https address that speaks OpenAI's chat format",
    "A trainer key (step 5)",
  ],
});

// The real platform limits from the RL front door, shown wherever they matter.
export const RL_LIMITS = Object.freeze({
  liveSandboxes: 20,
  idleMinutes: 15,
  maxHours: 4,
  retryAfterSeconds: 30,
  startMinutes: 15,
  requestMb: 2,
  replyMb: 8,
});

export const RL_COPY = Object.freeze({
  tab: "Train with RL",
  gloss: "RL (reinforcement learning) means your AI practises a task, gets a grade, and learns from the grade.",
  menuTitle: "Train with RL",
  menuBody: "Your trainer practises on this environment's tasks and learns from our grades.",
  menuUnsaved: "Save the environment first, so a trainer has an ID to connect to.",

  next: (label: string) => `Next: ${label.charAt(0).toLowerCase()}${label.slice(1)}`,
  current: "You are here",
  stageOf: (n: number, total: number) => `Step ${n} of ${total}`,
  troubleshoot: "Something not working?",
  fromTerminal: "From your terminal",
  // The App / Terminal switch beside each step's title.
  doIn: "Do this in",
  app: "App",
  terminal: "Terminal",
  terminalIntro: "The same step from your terminal. Whatever you run shows up in the app under Runs.",
  terminalCodeIntro: "The commands for this step",
  terminalNone: "This step has no terminal commands. Switch back to App.",
  // One banner instead of a pill on every sample element.
  prototype: "Prototype: parts of these screens use sample data until their backend ships.",
  prototypeLink: "What still needs a backend",
  prototypeTitle: "What still needs a backend",
  details: (what: string) => `Show ${what}`,
  hideDetails: (what: string) => `Hide ${what}`,
  notBacked: "Finish building this environment first, so a trainer has an environment ID to connect to.",
  openOverview: "Open Overview",
  viewer: (what: string) => `You don't have permission to ${what}.`,

  // Zone banners.
  handoffTitle: "Switch to your terminal",
  handoffBody:
    "Setup is done. Training runs in your code, on your machines, with our SDK or CLI. You don't need to come back until you want to see results: every attempt and its grade show up here on their own.",
  backTitle: "Back in Future AGI",
  backBody: "Nothing to upload. Every attempt your trainer made is already here.",

  // Whole-tab voice state.
  voiceTitle: "RL training works with chat agents for now",
  voiceBody: "This environment tests a voice agent. You can still run simulations on it. Voice training is planned.",
  voiceAction: "Run a simulation",
});

// What a trainer can report back, and what each turns on here. The first is
// the whole point: grades need no work.
export interface SendBackPath {
  id: "grades" | "runStep" | "metrics" | "exam";
  title: string;
  send: string;
  how: string;
  unlocks: string;
  status: "review" | "planned" | "works" | "see_exam";
  icon: string;
}

export const SEND_BACK_PATHS: readonly SendBackPath[] = Object.freeze([
  {
    id: "grades",
    title: "Attempts and grades",
    send: "Nothing",
    how: "Automatic",
    unlocks: "Step 8's attempts list, pass rates per rule, and the health checks",
    status: "review",
    icon: "solar:check-circle-linear",
  },
  {
    id: "runStep",
    title: "Run name and round number",
    send: "Two short values per attempt",
    how: 'SDK: episode(ENV, task=t, run="my-run", step=37). Open protocol: headers X-Training-Run and X-Training-Step',
    unlocks: "The learning curve per run, and run against run",
    status: "planned",
    icon: "solar:tag-linear",
  },
  {
    id: "metrics",
    title: "Training numbers",
    send: "Loss, learning rate, anything your trainer logs, as spans through traceAI",
    how: "Set up tracing in an Observe project (below)",
    unlocks: "Charts in an Observe project today. Loss beside pass rate in step 8 later",
    status: "works",
    icon: "solar:graph-up-linear",
  },
  {
    id: "exam",
    title: "Your trained model, for the exam",
    send: "The web address your model answers on",
    how: "Step 9",
    unlocks: "The exam score and the ship or don't-ship answer",
    status: "see_exam",
    icon: "solar:diploma-linear",
  },
]);
