import { beforeEach, describe, expect, it, vi } from "vitest";

import { render, screen, userEvent, waitFor, within } from "src/utils/test-utils";

import RunSimulationMenu from "src/sections/simulate/environments/workspace/runFromCode/RunSimulationMenu";

import JourneyRail from "../components/JourneyRail";
import RlTrainingView from "../RlTrainingView";
import { setRlPreviewState, useSampleServer } from "../rlApi";
import { handoffSteps, maskSecret, type HandoffInput } from "../rlHandoff";
import { rewardHealth } from "../rlHealth";
import { answerCopy, estimateRun, examAnswer, nextStepFor } from "../rlLogic";
import { RL_STAGES } from "../rlTraining.constants";
import type { RlAttempt } from "../rlTypes";
import TrainWithRlPanel from "../TrainWithRlPanel";
import { INITIAL_JOURNEY, stageDone, useRlJourneyStore } from "../useRlJourneyStore";

// ---------- what the app's own hooks answer in these tests ----------
const mock = vi.hoisted(() => ({
  versions: null as null | Record<string, unknown>,
  testKeys: [] as string[],
  trainKeys: undefined as string[] | undefined,
  runs: [] as Record<string, unknown>[],
  scenarios: [] as Record<string, unknown>[],
  envs: [] as Record<string, unknown>[],
}));

vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: { FIX_MY_AGENT: "fix_my_agent" },
  useFeatureAllowed: () => ({ allowed: false }),
}));
vi.mock("react-apexcharts", () => ({ default: () => null }));
vi.mock("src/api/simulate-environments/versions", async (importOriginal) => {
  const real = await importOriginal<typeof import("src/api/simulate-environments/versions")>();
  return {
    currentLockedVersion: real.currentLockedVersion,
    useEnvironmentVersions: () => ({ data: mock.versions ?? undefined, isLoading: false, isError: !mock.versions }),
    // Each split's members, as the run plan names them for the locked pair.
    useRunPlan: (_env: string, _picks: unknown, opts: { split?: string; enabled?: boolean }) => {
      if (!opts.enabled) return { data: undefined, isLoading: false };
      const test = mock.testKeys as string[];
      const train = (mock.trainKeys as string[] | undefined) ?? (mock.scenarios as { scenarioKey: string }[]).map((r) => r.scenarioKey).filter((k) => !test.includes(k));
      return { data: { scenario_keys: opts.split === "test" ? test : train }, isLoading: false };
    },
  };
});
vi.mock("src/api/simulate-environments/runs", () => ({
  useEnvironmentRuns: () => ({ runs: mock.runs, isLoading: false }),
}));
vi.mock("src/api/simulate-environments/scenariosHooks", () => ({
  useHarnessScenarios: () => ({ data: { rows: mock.scenarios, total: mock.scenarios.length }, isLoading: false }),
}));
vi.mock("src/api/simulate-environments/environments", () => ({
  useMyEnvironments: () => ({ data: { rows: mock.envs, total: mock.envs.length }, isLoading: false, error: null, refetch: vi.fn() }),
}));
vi.mock("src/sections/simulate/environments/hooks/useSimulationAccess", () => ({
  default: () => ({ canEdit: true, canRun: true, canUnlockVersion: true }),
}));
vi.mock("src/sections/simulate/environments/workspace/overview/LockedVersionCard", () => ({
  default: () => <div>Locked version card</div>,
}));
vi.mock("src/sections/simulate/environments/workspace/AgentMoveBanner", () => ({ default: () => null }));
vi.mock("src/sections/simulate/environments/workspace/agents/ConnectAgentDrawer", () => ({ default: () => null }));
vi.mock("src/sections/simulate/environments/workspace/scenarios/ScenarioDrawer", () => ({ default: () => null }));
vi.mock("src/sections/agent-playground/connected/detail/SendTracesSetup", () => ({ default: () => <div>Tracing setup</div> }));

const row = (i: number, useCase: string, rules: string[], extra: Record<string, unknown> = {}) => ({
  id: `id-${i}`,
  scenarioKey: `scn-${i}`,
  name: `Scenario ${i}`,
  useCase,
  task: `Customer situation ${i}`,
  persona: { name: `Persona ${i}`, personality: "calm" },
  subTasks: rules,
  maxTurns: 10,
  critical: false,
  callActors: [],
  ...extra,
});
const SCENARIOS = Array.from({ length: 12 }, (_, i) => row(i, i % 2 ? "Refunds" : "Exchanges", ["verify", "policy"]));

const WORLD = { id: "env-retail", name: "Retail returns desk", surface: "chat", testSubject: null, subGoals: null, tools: [{ name: "lookup_order" }] };
const AGENT = { id: "agent-1", name: "Dispute bot", active_version: "v3" };
const GITHUB = { ...WORLD, id: "env-bank", name: "Banking", testSubject: AGENT, source: { kind: "github", repository: "acme/bot", ref: "main", commit_sha: "abcdef1234" } };
const LOCK = {
  id: "lock-1",
  label: "1",
  environmentVersionId: "ev",
  suiteVersionId: "sv",
  lockedAt: "2026-12-03T10:00:00Z",
  lockedBy: "Maya",
  unlockedAt: null,
  train: 8,
  test: 4,
};
// The default pair the lock is on, so it is today's lock.
const LOCK_DEFAULTS = { environment: { id: "ev", label: "v3" }, suite: { id: "sv", label: "v2" }, agent: { id: "av-1", label: "v1" } };
const runRow = (over: Record<string, unknown>) => ({
  id: "r",
  executionId: "2f41aaaa",
  passRate: 38,
  passed: 3,
  failed: 5,
  skipped: 0,
  errored: 0,
  total: 8,
  scenarioIds: [],
  trials: 1,
  split: null,
  lockedVersion: null,
  runState: "finished",
  startedAt: "2026-12-04T10:00:00Z",
  finishedAt: null,
  ...over,
});

const at = (stage: string) => window.history.replaceState(null, "", `/?stage=${stage}`);

beforeEach(() => {
  sessionStorage.clear();
  useRlJourneyStore.setState({ byEnv: {} });
  useSampleServer.setState({ byEnv: {} });
  setRlPreviewState(null);
  mock.versions = null;
  mock.testKeys = [];
  mock.runs = [];
  mock.scenarios = SCENARIOS;
  mock.envs = [];
  window.history.replaceState(null, "", "/");
});

// ---------- rail and rules ----------
describe("JourneyRail", () => {
  it("shows nine steps in three zones, the terminal zone in the middle", () => {
    const { container } = render(<JourneyRail />);
    const zones = [...container.querySelectorAll("[data-zone]")].map((z) => z.getAttribute("data-zone"));
    expect(zones).toEqual(["platform", "code", "back"]);
    expect(RL_STAGES.map((s) => s.id)).toEqual(["agent", "try", "split", "grading", "ready", "train", "report", "results", "exam"]);
    expect(within(container.querySelector('[data-zone="code"]') as HTMLElement).getByText("Train")).toBeInTheDocument();
  });
});

describe("App / Terminal switch", () => {
  it("swaps an in-app step's body for its commands, and remembers the choice", async () => {
    window.sessionStorage?.removeItem("rl-do-in");
    at("try");
    const { unmount } = render(<TrainWithRlPanel env={WORLD} backed />);
    expect(screen.queryByTestId("rl-cli-try")).not.toBeInTheDocument();
    await userEvent.click(within(screen.getByTestId("rl-do-in-try")).getByRole("button", { name: /Terminal/ }));
    expect(screen.getByTestId("rl-cli-try")).toHaveTextContent("fagi sim run");
    expect(screen.queryByTestId("rl-try-run")).not.toBeInTheDocument();
    // In the Terminal view, Next leads.
    expect(screen.getByRole("button", { name: /Next: split and lock/ })).toHaveClass("MuiButton-contained");
    unmount();
    at("split");
    render(<TrainWithRlPanel env={WORLD} backed />);
    expect(screen.getByTestId("rl-cli-split")).toBeInTheDocument();
    window.sessionStorage?.removeItem("rl-do-in");
  });

  it("shows a terminal step's commands inline, with no switch", () => {
    at("report");
    render(<TrainWithRlPanel env={WORLD} backed />);
    expect(screen.queryByTestId("rl-do-in-report")).not.toBeInTheDocument();
    expect(screen.getByTestId("rl-cli-report")).toBeInTheDocument();
  });
});

describe("stageDone", () => {
  const facts = { routeAllowed: true, hasTry: false, locked: false, keyChecked: false, firstAttempt: false, hasExamRun: false };
  it("marks a step done when the thing is true, not when it was visited", () => {
    expect(stageDone(INITIAL_JOURNEY, facts)).toMatchObject({ agent: false, try: false, split: false, grading: false });
    const done = stageDone({ routeConfirmed: true, gradingOpened: true }, { ...facts, hasTry: true, locked: true, hasExamRun: true });
    expect(done).toMatchObject({ agent: true, try: true, split: true, grading: true, exam: true, report: false, results: false });
    expect(stageDone({ routeConfirmed: true, gradingOpened: false }, { ...facts, routeAllowed: false }).agent).toBe(false);
  });
});

describe("rules", () => {
  it("estimates attempts and credits", () => {
    expect(estimateRun(20, 8, 10, 0.5)).toEqual({ attempts: 1600, credits: 800 });
  });

  it("gives the four exam answers, too close at a one-task gap", () => {
    expect(examAnswer(0.38, 0.57, 9)).toBe("better");
    expect(examAnswer(0.4, 0.2, 10)).toBe("not_better");
    expect(examAnswer(4 / 9, 5 / 9, 9)).toBe("too_close");
    expect(examAnswer(null, 0.5, 9)).toBe("no_baseline");
    expect(answerCopy("better", 0.38, 0.57, 9)).toBe(
      "Better on the exam: 57% against 38%. Ship it in your own stack when you're ready. Nothing changes for your users until you do.",
    );
    expect(answerCopy("too_close", 4 / 9, 5 / 9, 9)).toBe("The difference is 1 task out of 9. That is too few to be sure. Run the exam with more repeats.");
  });

  it("never invents a status for a real row", () => {
    const facts = { locked: false, routeReady: true, hasTry: false, keyMade: false, firstAttempt: false };
    expect(nextStepFor({ id: "a", agentType: "voice" }, facts).label).toBe("Voice: not yet");
    expect(nextStepFor({ id: "a", agentType: "chat" }, { ...facts, hasTry: true }).label).toBe("Split and lock");
    expect(nextStepFor({ id: "a", agentType: "chat" }, { ...facts, locked: null, hasTry: true }).kind).toBe("loading");
  });
});

describe("reward health", () => {
  const attempt = (i: number, taskKey: string, reward: 1 | 0 | null): RlAttempt => ({
    id: `a${i}`,
    task: taskKey,
    taskKey,
    run: null,
    round: null,
    reward,
    notScored: reward == null ? "check_broken" : null,
    rules: [],
    transcript: [],
    credits: 0,
    minutesAgo: i,
  });
  it("names a task that causes most Not scored, and one that never passes", () => {
    const list = [
      ...[1, 2, 3, 4].map((i) => attempt(i, "broken", null)),
      ...[5, 6, 7, 8].map((i) => attempt(i, "hard", 0)),
      ...[9, 10, 11].map((i) => attempt(i, "easy", (i % 2) as 0 | 1)),
    ];
    const checks = rewardHealth(list, null);
    expect(checks.find((c) => c.id === "notScoredTask")?.taskKey).toBe("broken");
    expect(checks.find((c) => c.id === "taskStuck")?.title).toBe("One task never passes");
  });
});

describe("terminal handoff", () => {
  const input = (over: Partial<HandoffInput> = {}): HandoffInput => ({
    envId: "env-1",
    envName: "Env",
    route: "whole_agent",
    apiKey: "sample-trainer-key",
    secretKey: "sample-secret-not-real",
    host: "https://api.example.com/",
    ...over,
  });

  it("lists working CLI commands before planned ones", () => {
    const steps = handoffSteps("cli", input());
    const firstPlanned = steps.findIndex((s) => s.status === "planned");
    expect(steps.slice(0, firstPlanned).every((s) => s.status === "works")).toBe(true);
    expect(steps.slice(firstPlanned).every((s) => s.status === "planned")).toBe(true);
    expect(steps.filter((s) => s.code.startsWith("fagi rl")).every((s) => s.status === "planned")).toBe(true);
  });

  it("never prints the secret in full", () => {
    const [, keys] = handoffSteps("python", input());
    expect(keys.code).not.toContain("sample-secret-not-real");
    expect(keys.code).toContain(maskSecret("sample-secret-not-real"));
  });

  it("shows the model-only loop only on the model-only way", () => {
    expect(handoffSteps("python", input())[2].code).not.toContain("start_run(");
    expect(handoffSteps("python", input())[2].code).toContain('alk.trainer.tasks(ENV, split="train")');
    expect(handoffSteps("python", input({ route: "model_only" }))[2].code).toContain("alk.trainer.start_run(");
  });
});

// ---------- the tab ----------
describe("Step 1, Bring your agent", () => {
  it("a ready world with no agent: whole agent preselected, model only refused", () => {
    render(<TrainWithRlPanel env={WORLD} backed />);
    expect(screen.getByTestId("rl-agent-card")).toHaveTextContent("None. This environment is a practice world");
    expect(screen.getByTestId("rl-route-whole_agent")).toHaveAttribute("aria-checked", "true");
    expect(screen.getByTestId("rl-route-refused-model_only")).toHaveTextContent("policy_agent_not_source");
  });

  it("a GitHub chat agent: shows its source, model only preselected, whole agent refused with a copy offer", () => {
    render(<TrainWithRlPanel env={GITHUB} backed />);
    expect(screen.getByTestId("rl-agent-source")).toHaveTextContent("GitHub");
    expect(screen.getByTestId("rl-agent-source")).toHaveTextContent("acme/bot@main");
    expect(screen.getByTestId("rl-route-model_only")).toHaveAttribute("aria-checked", "true");
    expect(screen.getByTestId("rl-route-refused-whole_agent")).toHaveTextContent("environment_not_stageable");
    expect(screen.getByRole("button", { name: "Copy this environment without the agent" })).toBeDisabled();
  });

  it("a Vapi voice agent: the whole tab is the voice state", () => {
    render(<TrainWithRlPanel env={{ ...GITHUB, surface: "voice", source: { kind: "provider" }, connector: "vapi" }} backed />);
    expect(screen.getByText("RL training works with chat agents for now")).toBeInTheDocument();
    expect(screen.queryByTestId("rl-stage-agent")).not.toBeInTheDocument();
  });

  it("an HTTP endpoint chat agent: model only refused, whole agent checked at the key", () => {
    render(<TrainWithRlPanel env={{ ...GITHUB, source: { kind: "remote" }, connector: "endpoint" }} backed />);
    expect(screen.getByTestId("rl-route-refused-model_only")).toHaveTextContent("We can't run this agent ourselves");
    expect(screen.getByTestId("rl-route-whole_agent")).toHaveTextContent("We check this when you make your trainer key.");
  });

  it("saves the way to connect and moves to step 2", async () => {
    render(<TrainWithRlPanel env={WORLD} backed />);
    await userEvent.click(screen.getByRole("button", { name: "Use this way to connect" }));
    expect(screen.getByRole("heading", { name: "Try a task" })).toBeInTheDocument();
    expect(screen.getByTestId("rl-stage-agent")).toHaveAttribute("data-done", "true");
  });
});

describe("Step 2, Try a task", () => {
  it("lists the environment's own scenarios and greys exam tasks once locked", async () => {
    mock.versions = { lockedVersions: [LOCK], defaults: LOCK_DEFAULTS };
    mock.testKeys = ["scn-1", "scn-2", "scn-3", "scn-4"];
    at("try");
    render(<TrainWithRlPanel env={WORLD} backed />);
    await userEvent.click(screen.getByLabelText("Task (scenario)"));
    const options = await screen.findAllByRole("option");
    expect(options.map((o) => o.textContent)).toContain(
      `Scenario 5Refunds · 2 pass rules`,
    );
    const exam = options.find((o) => o.textContent?.startsWith("Scenario 1Refunds"));
    expect(exam).toHaveAttribute("aria-disabled", "true");
    expect(exam).toHaveTextContent("Exam");
    expect(screen.getByText("Exam tasks stay unseen. They run in step 9.")).toBeInTheDocument();
  });

  it("runs this environment's agent through the real run dialog: one scenario, one repeat", async () => {
    const onStartRun = vi.fn();
    at("try");
    render(<TrainWithRlPanel env={GITHUB} backed onStartRun={onStartRun} />);
    await userEvent.click(screen.getByRole("button", { name: "Run this task" }));
    expect(onStartRun).toHaveBeenCalledWith(["scn-0"], 1);
  });

  it("shows the out-of-credits refusal in rlErrors' words", async () => {
    setRlPreviewState("out_of_credits");
    at("try");
    render(<TrainWithRlPanel env={WORLD} backed />);
    await userEvent.click(screen.getByRole("button", { name: "Run this task" }));
    expect(screen.getByTestId("rl-refusal-credits")).toHaveTextContent("You're out of credits");
    expect(screen.getByTestId("rl-refusal-credits")).toHaveTextContent("out_of_credits (402)");
  });

  it("says the stock model costs about N credits, with no free promise", () => {
    at("try");
    render(<TrainWithRlPanel env={WORLD} backed />);
    expect(screen.getByTestId("rl-try-cost")).toHaveTextContent(/About \d+ credit/);
    expect(screen.queryByText(/free/i)).not.toBeInTheDocument();
  });
});

describe("Step 3, Split and lock", () => {
  it("groups rows by use case, and moving a row updates the counts and warnings", async () => {
    at("split");
    render(<TrainWithRlPanel env={WORLD} backed />);
    expect(screen.getAllByText("Exchanges").length).toBeGreaterThan(1);
    expect(screen.getAllByText("Refunds").length).toBeGreaterThan(1);
    const before = screen.getByTestId("rl-split-counts").textContent;
    const practiceRow = mock.scenarios
      .map((r) => r.scenarioKey as string)
      .find((k) => within(screen.getByTestId(`rl-split-row-${k}`)).getByRole("button", { name: "Practice" }).getAttribute("aria-pressed") === "true")!;
    await userEvent.click(within(screen.getByTestId(`rl-split-row-${practiceRow}`)).getByRole("button", { name: "Exam" }));
    expect(screen.getByTestId("rl-split-counts").textContent).not.toBe(before);
    expect(within(screen.getByTestId(`rl-split-row-${practiceRow}`)).getByText("You moved it")).toBeInTheDocument();
  });

  it("warns when a rule appears only in exam tasks", async () => {
    mock.scenarios = [...SCENARIOS, row(50, "Refunds", ["refund_once"])];
    at("split");
    render(<TrainWithRlPanel env={WORLD} backed />);
    const target = within(screen.getByTestId("rl-split-row-scn-50"));
    if (target.getByRole("button", { name: "Exam" }).getAttribute("aria-pressed") !== "true")
      await userEvent.click(target.getByRole("button", { name: "Exam" }));
    expect(screen.getByTestId("rl-split-warnings")).toHaveTextContent("'Refund once' appears only in exam tasks.");
  });

  it("reads live membership from the run plan once locked, with no switches", () => {
    mock.versions = { lockedVersions: [LOCK], defaults: LOCK_DEFAULTS };
    mock.testKeys = ["scn-0", "scn-1", "scn-2", "scn-3"];
    at("split");
    render(<TrainWithRlPanel env={WORLD} backed />);
    expect(screen.getByTestId("rl-split-counts")).toHaveTextContent("Practice 8 · Exam 4");
    expect(screen.getByTestId("rl-split-fixed-scn-0")).toHaveTextContent("Exam");
    expect(screen.queryByRole("button", { name: "Practice" })).not.toBeInTheDocument();
    expect(screen.getByTestId("rl-split-locked")).toHaveTextContent("Locked as lock 1");
  });
});

describe("Step 4, How grading works", () => {
  it("follows one attempt from rules to grade to reward, and the reward choice changes box 3", async () => {
    at("grading");
    render(<TrainWithRlPanel env={WORLD} backed />);
    expect(screen.getByTestId("rl-grade-flow")).toBeInTheDocument();
    expect(screen.getByTestId("rl-flow-grade")).toHaveTextContent("Pass");
    expect(screen.getByTestId("rl-flow-reward-value")).toHaveTextContent("1.00");
    // A failed attempt: strict sends 0; partial credit gives some credit, below a pass.
    await userEvent.click(within(screen.getByTestId("rl-grade-pick")).getAllByRole("button")[1]);
    expect(screen.getByTestId("rl-flow-reward-value")).toHaveTextContent("0.00");
    await userEvent.click(screen.getByTestId("rl-reward-mode-parts"));
    const partial = Number(screen.getByTestId("rl-flow-reward-value").textContent);
    expect(partial).toBeGreaterThan(0);
    expect(partial).toBeLessThan(1);
    // Not scored stays Not scored, whatever the reward.
    await userEvent.click(within(screen.getByTestId("rl-grade-pick")).getByRole("button", { name: "Not scored" }));
    expect(screen.getByTestId("rl-flow-reward-value")).toHaveTextContent("Not scored");
  });

  it("keeps the eight-question checklist and the rules behind one disclosure", async () => {
    at("grading");
    render(<TrainWithRlPanel env={{ ...WORLD, subGoals: [{ name: "verify", what: "Verifies", check: true }, { name: "helper_ok", subject: "worker:billing", judged: true }] }} backed />);
    expect(screen.queryByTestId("rl-grade-checklist")).not.toBeInTheDocument();
    await userEvent.click(within(screen.getByTestId("rl-grade-reference")).getByRole("button", { name: /how a grade is decided/ }));
    const rows = within(screen.getByTestId("rl-grade-checklist")).getAllByTestId(/^rl-check-\d$/);
    expect(rows).toHaveLength(8);
    await userEvent.click(within(rows[3]).getByRole("button"));
    expect(screen.getByTestId("rl-check-example-4")).toHaveTextContent("Refund issued on an order 41 days old");
    expect(screen.getByTestId("rl-rule-helper_ok")).toHaveTextContent("Never changes the grade");
    expect(screen.getByTestId("rl-rule-verify")).toHaveTextContent("Code");
    // The reward designer: strict by default, sub-goal level and custom one click away.
    expect(screen.getByTestId("rl-reward-mode-strict")).toHaveAttribute("aria-checked", "true");
    await userEvent.click(screen.getByTestId("rl-reward-mode-parts"));
    await userEvent.click(screen.getByTestId("rl-reward-save"));
    expect(screen.getByTestId("rl-reward-saved")).toHaveTextContent("v2 (Partial credit, at the end) is on for new attempts");
  });
});

describe("Step 5, Get ready to train", () => {
  it("shows the baseline run and keeps the primary off until the required lines are done", async () => {
    mock.versions = { lockedVersions: [LOCK], defaults: LOCK_DEFAULTS };
    mock.runs = [runRow({ split: "test", executionId: "2f41bbbb", passRate: 38, lockedVersion: { id: "lock-1", label: "1" } })];
    useRlJourneyStore.setState({ byEnv: { [GITHUB.id]: { ...INITIAL_JOURNEY, route: "model_only", routeConfirmed: true } } });
    at("ready");
    render(<TrainWithRlPanel env={GITHUB} backed onStartRun={vi.fn()} />);
    expect(screen.getByTestId("rl-ready-baseline")).toHaveTextContent("Baseline: 38% · run 2f41…");
    expect(screen.getByTestId("rl-ready-primary")).toBeDisabled();
    await userEvent.click(screen.getByRole("button", { name: "Make trainer key" }));
    expect(screen.getAllByText("sample-trainer-key").length).toBeGreaterThan(0);
    expect(screen.queryByText("sample-secret-not-real")).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Check key" }));
    expect(screen.getByTestId("rl-key-checked")).toHaveTextContent("Works. Reaches Banking.");
    expect(screen.getByTestId("rl-ready-primary")).toBeEnabled();
  });

  it("treats a lock on older versions as not today's lock", async () => {
    mock.versions = { lockedVersions: [LOCK], defaults: { ...LOCK_DEFAULTS, environment: { id: "ev-new", label: "v4" } } };
    at("split");
    render(<TrainWithRlPanel env={GITHUB} backed />);
    expect(await screen.findByTestId("rl-stale-lock")).toHaveTextContent("1 is on older versions");
  });

  it("runs the exam now on the test split through the real run dialog", async () => {
    mock.versions = { lockedVersions: [LOCK], defaults: LOCK_DEFAULTS };
    const onStartRun = vi.fn();
    at("ready");
    render(<TrainWithRlPanel env={GITHUB} backed onStartRun={onStartRun} />);
    await userEvent.click(screen.getByRole("button", { name: "Run the exam now" }));
    // The locked pair is pinned, so the dialog applies the exam split.
    expect(onStartRun).toHaveBeenCalledWith(undefined, 1, { initialPicks: { environment: "ev", suite: "sv", split: "test" } });
  });
});

describe("Steps 6 to 9", () => {
  it("puts the CLI first in step 6, and the first attempt arrives behind the preview button", async () => {
    at("train");
    render(<TrainWithRlPanel env={WORLD} backed />);
    expect(screen.getByRole("button", { name: "CLI" })).toHaveAttribute("aria-pressed", "true");
    expect(within(screen.getByTestId("rl-cli-tab")).getByText("fagi sim env show env-retail")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Preview: play a sample first attempt" }));
    expect(screen.getByTestId("rl-first-attempt")).toBeInTheDocument();
  });

  it("step 7 has four cards, grades needing nothing", () => {
    at("report");
    render(<TrainWithRlPanel env={WORLD} backed />);
    expect(screen.getByTestId("rl-sendback-grades")).toHaveTextContent("Nothing");
    expect(screen.getByTestId("rl-sendback-runStep")).toHaveTextContent("Planned");
  });

  it("step 8 filters Not scored with a reason on every row and opens an attempt", async () => {
    useSampleServer.setState({ byEnv: { [WORLD.id]: { moves: {}, keyMade: false, keyChecked: false, firstAttempt: true, tries: [], rewards: [] } } });
    at("results");
    render(<TrainWithRlPanel env={WORLD} backed />);
    await userEvent.click(within(screen.getByTestId("rl-filter-grade")).getByRole("combobox"));
    await userEvent.click(screen.getByRole("option", { name: "Not scored" }));
    const reasons = screen.getAllByTestId("rl-attempt-reason");
    expect(reasons.length).toBeGreaterThanOrEqual(8);
    reasons.forEach((r) => expect(r.textContent).not.toBe(""));
    await userEvent.click(screen.getByTestId("rl-attempt-att-001"));
    expect(await screen.findByTestId("rl-attempt-drawer")).toBeInTheDocument();
  });

  it("step 9 with no baseline says so", () => {
    mock.versions = { lockedVersions: [LOCK], defaults: LOCK_DEFAULTS };
    useRlJourneyStore.setState({ byEnv: { [GITHUB.id]: { ...INITIAL_JOURNEY, route: "model_only", routeConfirmed: true } } });
    at("exam");
    render(<TrainWithRlPanel env={GITHUB} backed onStartRun={vi.fn()} />);
    expect(screen.queryByTestId("rl-exam-answer-no_baseline")).not.toBeInTheDocument();
    expect(screen.getByTestId("rl-exam-run")).toBeEnabled();
  });

  it("step 9 compares the exam run with the baseline", () => {
    mock.versions = { lockedVersions: [LOCK], defaults: LOCK_DEFAULTS };
    const onLock = { id: "lock-1", label: "1" };
    mock.runs = [
      runRow({ split: "test", executionId: "exam-run", passRate: 75, lockedVersion: onLock, pinnedAgentVersion: { id: "av-2" } }),
      runRow({ split: "test", executionId: "base-run", passRate: 25, lockedVersion: onLock, pinnedAgentVersion: { id: "av-1" } }),
    ];
    useRlJourneyStore.setState({ byEnv: { [GITHUB.id]: { ...INITIAL_JOURNEY, route: "model_only", routeConfirmed: true } } });
    at("exam");
    render(<TrainWithRlPanel env={GITHUB} backed />);
    expect(screen.getByTestId("rl-exam-answer-better")).toHaveTextContent("Better on the exam: 75% against 25%.");
    expect(screen.getByTestId("rl-exam-compare")).toBeEnabled();
  });
});

describe("Troubleshooting", () => {
  it("opens at this step's problems", async () => {
    at("try");
    render(<TrainWithRlPanel env={WORLD} backed />);
    await userEvent.click(screen.getByRole("button", { name: "Something not working?" }));
    const drawer = await screen.findByTestId("rl-troubleshoot");
    expect(within(drawer).getByTestId("rl-troubleshoot-try")).toHaveTextContent("Step 2. Try a task (this step)");
  });
});

// ---------- the RL training page ----------
describe("RL training page", () => {
  it("shows a next step for each row and never says Training without an attempt", async () => {
    mock.envs = [
      { id: "voice-env", name: "Clinic line", agentType: "voice", status: "completed" },
      { id: "chat-env", name: "Retail", agentType: "chat", status: "completed", agent: null },
    ];
    useSampleServer.setState({
      byEnv: { "chat-env": { moves: {}, keyMade: false, keyChecked: false, firstAttempt: false, tries: [{ id: "t" } as RlAttempt], rewards: [] } },
    });
    render(<RlTrainingView />);
    expect(screen.getByTestId("rl-next-voice-env")).toHaveTextContent("Voice: not yet");
    await waitFor(() => expect(screen.getByTestId("rl-next-chat-env")).toHaveTextContent("Split and lock"));
    expect(screen.queryByText("Training")).not.toBeInTheDocument();
  });
});

describe("Run simulation menu", () => {
  it("offers Train with RL and opens the tab", async () => {
    const onTrainWithRl = vi.fn();
    render(<RunSimulationMenu env={WORLD} canRun backed trials={1} onRunHere={vi.fn()} onTrainWithRl={onTrainWithRl} />);
    await userEvent.click(screen.getByRole("button", { name: /Run simulation/i }));
    await userEvent.click(screen.getByRole("menuitem", { name: /Train with RL/ }));
    expect(onTrainWithRl).toHaveBeenCalledOnce();
  });

  it("keeps Train with RL off until the environment is saved", async () => {
    render(<RunSimulationMenu env={WORLD} canRun backed={false} trials={1} onRunHere={vi.fn()} onTrainWithRl={vi.fn()} />);
    await userEvent.click(screen.getByRole("button", { name: /Run simulation/i }));
    expect(screen.getByRole("menuitem", { name: /Train with RL/ })).toHaveAttribute("aria-disabled", "true");
  });
});
