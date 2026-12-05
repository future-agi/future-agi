/*
  Every refusal and failure the RL journey can meet, with its exact words (plan
  v2, "When things go wrong"). One module, so the inline refusals on each step
  and the troubleshooting drawer never say different things.

  Assumption (plan v2): the PRs don't say per reason which Not scored attempts
  are free, so no entry claims one is free beyond "free when the cause is on
  our side".
*/
import type { RlStageId } from "./rlTraining.constants";

export type RlActionKind =
  | "run_simulation"
  | "copy_environment"
  | "change_way"
  | "make_key"
  | "manage_keys"
  | "add_credits"
  | "open_split"
  | "open_results"
  | "add_scenarios"
  | "open_task"
  | "open_scenarios"
  | "open_passing";

export interface RlErrorEntry {
  id: string;
  codes: string[];
  // HTTP status the front door answers with, when it has one.
  status?: string;
  what: string;
  title: string;
  body: string;
  action?: { label: string; kind: RlActionKind };
  retries: string;
  charged: string;
  step: RlStageId;
}

const NO = "No";

export const RL_ERRORS: readonly RlErrorEntry[] = Object.freeze([
  {
    id: "voice",
    codes: ["environment_not_chat", "policy_agent_not_chat"],
    status: "422",
    what: "Voice agent",
    title: "RL training works with chat agents for now",
    body: "This environment tests a voice agent. You can still run simulations on it. Voice training is planned.",
    action: { label: "Run a simulation", kind: "run_simulation" },
    retries: NO,
    charged: NO,
    step: "agent",
  },
  {
    id: "not_source",
    codes: ["policy_agent_not_source"],
    status: "422",
    what: "Agent can't be run by us",
    title: "We can't run this agent ourselves",
    body: "Model-only training needs an agent from GitHub or an upload. Copy this environment without its agent to train your whole agent.",
    action: { label: "Copy environment", kind: "copy_environment" },
    retries: NO,
    charged: NO,
    step: "agent",
  },
  {
    id: "not_stageable",
    codes: ["environment_not_found", "environment_not_stageable"],
    status: "404",
    what: "Environment can't be opened by a trainer",
    title: "This environment can't be opened by an outside trainer yet",
    body: "It runs your agent's code. Use 'Future AGI runs my agent' instead.",
    action: { label: "Change way to connect", kind: "change_way" },
    retries: NO,
    charged: NO,
    step: "agent",
  },
  {
    id: "ambiguous_env",
    codes: ["environment_ambiguous"],
    status: "409",
    what: "Several environments match",
    title: "More than one environment matches",
    body: "Use the environment ID from step 6, not its name.",
    retries: NO,
    charged: NO,
    step: "train",
  },
  {
    id: "bad_key",
    codes: ["unauthorized", "key_refused"],
    status: "401",
    what: "Wrong key",
    title: "This key is not accepted",
    body: "It may be mistyped or disabled. Make a new trainer key.",
    action: { label: "Make trainer key", kind: "make_key" },
    retries: NO,
    charged: NO,
    step: "ready",
  },
  {
    id: "trainer_route",
    codes: ["rl_trainer_route_refused"],
    status: "403",
    what: "Trainer key used elsewhere",
    title: "A trainer key only works for training",
    body: "Use a normal key for everything else.",
    action: { label: "Manage keys", kind: "manage_keys" },
    retries: NO,
    charged: NO,
    step: "ready",
  },
  {
    id: "env_mismatch",
    codes: ["environment_mismatch"],
    status: "400",
    what: "Key tied to another environment",
    title: "This key belongs to another environment",
    body: "Make a trainer key on this environment, or use the key on the environment it was made for.",
    action: { label: "Make trainer key", kind: "make_key" },
    retries: NO,
    charged: NO,
    step: "ready",
  },
  {
    id: "test_refused",
    codes: ["test_split_refused"],
    status: "403",
    what: "Asked for exam tasks",
    title: "Exam tasks are kept from trainers",
    body: "Ask for the train split. The exam runs in step 9.",
    retries: NO,
    charged: NO,
    step: "train",
  },
  {
    id: "unknown_task",
    codes: ["unknown_task", "invalid_split"],
    status: "400",
    what: "Unknown task or split",
    title: "That task isn't in the practice set",
    body: "List the practice tasks again. The set changes when you lock a new version.",
    retries: NO,
    charged: NO,
    step: "train",
  },
  {
    id: "wrong_session",
    codes: ["session_id_missing", "episode_missing", "session_not_found"],
    status: "400, 404",
    what: "Wrong session",
    title: "That attempt isn't open",
    body: "Open a new attempt.",
    retries: NO,
    charged: NO,
    step: "train",
  },
  {
    id: "credits",
    codes: ["out_of_credits"],
    status: "402",
    what: "Out of credits",
    title: "You're out of credits",
    body: "New attempts are refused until you add credits. Attempts already running finish. Don't retry before topping up.",
    action: { label: "Add credits", kind: "add_credits" },
    retries: NO,
    charged: NO,
    step: "try",
  },
  {
    id: "busy",
    codes: ["rl_session_limit"],
    status: "429",
    what: "All copies busy",
    title: "All 20 practice copies are busy",
    body: "Your organisation can run 20 at once. The next one is refused, not queued. The SDK waits and tries again by itself for up to 16 minutes. Or run fewer at once.",
    retries: "SDK: yes",
    charged: NO,
    step: "try",
  },
  {
    id: "starting",
    codes: ["session_starting"],
    status: "503",
    what: "Copy starting",
    title: "Starting a private copy of the environment",
    body: "This can take up to 15 minutes. Nothing is wrong yet.",
    retries: "Yes, every 5 s",
    charged: NO,
    step: "try",
  },
  {
    id: "did_not_start",
    codes: ["sandbox_start_timed_out", "sandbox_lost", "sandbox_start_unavailable"],
    status: "410, 503",
    what: "Copy failed to start",
    title: "The private copy didn't start",
    body: "This attempt ended with no grade. You were not charged. Open a new attempt.",
    retries: NO,
    charged: NO,
    step: "try",
  },
  {
    id: "our_side",
    codes: ["sandbox_unavailable", "scheduler_unavailable"],
    status: "502, 503",
    what: "Our side unavailable",
    title: "Our side had a problem",
    body: "Try again in a moment. You were not charged.",
    retries: "Safe to retry",
    charged: NO,
    step: "train",
  },
  {
    id: "paused",
    codes: ["rl_admissions_closed"],
    status: "503",
    what: "Training paused by us",
    title: "New training attempts are paused",
    body: "Attempts already running will finish. We'll reopen soon.",
    retries: NO,
    charged: NO,
    step: "train",
  },
  {
    id: "expired",
    codes: ["session_expired"],
    status: "410",
    what: "Quiet too long",
    title: "The attempt timed out",
    body: "An attempt ends after 15 quiet minutes, or 4 hours in total. Open a new one.",
    retries: NO,
    charged: NO,
    step: "train",
  },
  {
    id: "cancelled",
    codes: ["session_cancelled", "environment_unlocked", "release_removed"],
    status: "410",
    what: "Key disabled or environment unlocked mid-run",
    title: "The attempt was cancelled",
    body: "The trainer key was disabled, or the environment was unlocked. Running attempts end with no grade. Lock again or make a new key, then restart. Only an admin or owner can unlock.",
    action: { label: "Open step 3", kind: "open_split" },
    retries: NO,
    charged: NO,
    step: "split",
  },
  {
    id: "closed",
    codes: ["session_closed"],
    status: "410",
    what: "Attempt already closed",
    title: "This attempt has already ended",
    body: "Read its grade in Results.",
    action: { label: "Open results", kind: "open_results" },
    retries: NO,
    charged: "n/a",
    step: "results",
  },
  {
    id: "request_big",
    codes: ["request_too_large"],
    status: "413",
    what: "Request too big",
    title: "That message is too large",
    body: "One request can carry 2 MB.",
    retries: NO,
    charged: NO,
    step: "train",
  },
  {
    id: "reply_big",
    codes: ["response_too_large"],
    status: "502",
    what: "Reply too big",
    title: "The tool's reply was too large",
    body: "Replies over 8 MB are refused. Ask the tool for less.",
    retries: NO,
    charged: NO,
    step: "train",
  },
  {
    id: "policy_private",
    codes: ["policy_endpoint_private", "policy_invalid"],
    status: "400",
    what: "Model server private",
    title: "We can't reach that model address",
    body: "Use a public https address that speaks OpenAI's chat format.",
    retries: NO,
    charged: NO,
    step: "try",
  },
  {
    id: "policy_not_called",
    codes: ["policy_not_called"],
    what: "Model server never called",
    title: "Your model server was never called",
    body: "There is nothing to grade, so this attempt is Not scored. Check the address and key.",
    retries: NO,
    charged: NO,
    step: "try",
  },
  {
    id: "tool_format",
    codes: ["unknown_tool_format"],
    status: "400",
    what: "Unknown tool format",
    title: "Unknown tool format",
    body: "Use ors, openai, anthropic or mcp.",
    retries: NO,
    charged: NO,
    step: "train",
  },
  {
    id: "abandoned",
    codes: ["abandoned"],
    what: "Trainer dropped off",
    title: "Abandoned",
    body: "Your trainer stopped before the attempt finished. It costs nothing today. Restart the trainer.",
    retries: NO,
    charged: "No today",
    step: "results",
  },
  {
    id: "too_few_test",
    codes: ["lock_too_few_test"],
    what: "Can't lock: too few exam tasks",
    title: "A lock needs at least 4 exam tasks",
    body: "Add scenarios, or move some to the exam.",
    action: { label: "Add scenarios", kind: "add_scenarios" },
    retries: NO,
    charged: "n/a",
    step: "split",
  },
  {
    id: "too_few_train",
    codes: ["lock_too_few_train"],
    what: "Can't lock: no practice task",
    title: "A lock needs at least 1 practice task",
    body: "Add scenarios, or move some to the exam.",
    action: { label: "Add scenarios", kind: "add_scenarios" },
    retries: NO,
    charged: "n/a",
    step: "split",
  },
  {
    id: "split_fixed",
    codes: ["split_fixed", "version_already_locked"],
    status: "409",
    what: "Can't move a scenario",
    title: "This scenario's set is fixed",
    body: "An earlier lock placed it. A scenario keeps its set forever, so scores stay comparable.",
    retries: NO,
    charged: "n/a",
    step: "split",
  },
  {
    id: "version_locked",
    codes: ["version_locked"],
    status: "409",
    what: "Can't delete",
    title: "This version is locked",
    body: "Unlock it first. Only an admin or owner can.",
    retries: NO,
    charged: "n/a",
    step: "split",
  },
  {
    id: "many_not_scored",
    codes: ["health_not_scored"],
    what: "Many Not scored on one task",
    title: "One task causes most Not scored attempts",
    body: "Its check may be broken. Open the task, or tell us.",
    action: { label: "Open task", kind: "open_task" },
    retries: "n/a",
    charged: "Not scored attempts caused by us are free",
    step: "results",
  },
  {
    id: "no_variance",
    codes: ["health_no_variance"],
    what: "Every attempt passes, or fails",
    title: "Grades don't vary",
    body: "There is nothing to learn from. Add harder (or easier) practice tasks.",
    action: { label: "Open scenarios", kind: "open_scenarios" },
    retries: "n/a",
    charged: "n/a",
    step: "results",
  },
  {
    id: "shortcut",
    codes: ["health_shortcut"],
    what: "Practice up, exam flat",
    title: "Practice grades rose but the exam didn't",
    body: "The AI may have found a shortcut. Read a few passing attempts before training more.",
    action: { label: "Open passing attempts", kind: "open_passing" },
    retries: "n/a",
    charged: "n/a",
    step: "results",
  },
  {
    id: "worse",
    codes: ["exam_not_better"],
    what: "Trained model worse",
    title: "Not better on the exam",
    body: "Nothing has changed for your users. Don't ship. Go back to an earlier saved copy of the model.",
    retries: "n/a",
    charged: "n/a",
    step: "exam",
  },
]);

const BY_CODE = new Map<string, RlErrorEntry>();
RL_ERRORS.forEach((e) => e.codes.forEach((c) => BY_CODE.set(c, e)));
// A bare 401 has no code of its own.
BY_CODE.set("401", RL_ERRORS.find((e) => e.id === "bad_key") as RlErrorEntry);

export function rlError(code: string | null | undefined): RlErrorEntry | null {
  if (!code) return null;
  return BY_CODE.get(code) ?? null;
}

export const errorsForStep = (step: RlStageId) => RL_ERRORS.filter((e) => e.step === step);

// Known SDK gap, printed in step 6 until fixed.
export const SDK_GAP =
  "If opening an attempt is refused, the SDK may not tell you why (the reason code is lost). Out of credits and a paused service can look like ActionAmbiguous. Check this page's 'Did it work?' panel for the real reason.";
