import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import {
  render,
  screen,
  userEvent,
  waitFor,
  within,
} from "src/utils/test-utils";

import type { RlAccess } from "src/api/rl-training/rlAccess";
import { paths } from "src/routes/paths";

import { UI_ONLY_FEATURES } from "../../../uiOnlyFeatures";
import RunSimulationMenu from "../RunSimulationMenu";
import {
  CLIENT_FIRST_WITH,
  CI_PASS_THRESHOLD,
  CLIENT_INSTALL,
  CLOUD_API_URL,
  ciBlocks,
  cliSteps,
  nodeBlocks,
  openRewardExample,
  pythonBlocks,
  visibleTabs,
} from "../runFromCode";

// A wrapped command is split into runs (a flag with its value) inside its
// <pre>, so it is found by the whole block's text.
const getCommand = (panel: HTMLElement, command: string) =>
  within(panel).getByText(
    (_, el) => el?.tagName === "PRE" && el.textContent === command,
  );

const capability = vi.hoisted(() => ({ allowed: true }));
const policyState = vi.hoisted(() => ({
  data: {
    max_run_credits: null as number | null,
    updated_at: null as string | null,
    can_edit: true,
    billing_active: true,
  },
}));
vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: { FIX_MY_AGENT: "fix_my_agent" },
  useFeatureAllowed: () => ({ allowed: capability.allowed }),
}));
vi.mock("src/api/simulate-environments/runPolicy", () => ({
  useSimulationRunPolicy: () => ({ data: policyState.data }),
}));
const rlAccessState = vi.hoisted(() => ({
  // useRlAccess's mapped shape (accessFromApi).
  data: {
    environmentId: "6f1c2a90-env",
    locked: true,
    lock: {
      id: "lock-1",
      label: "v1",
      trainTasks: 12,
      testTasks: 8,
      servedToTrainers: true,
      envName: "refunds_desk_v1",
      modelEnvName: "Refunds desk",
      baseUrl: "https://api.futureagi.com/simulate/api/rl/v1",
    },
    sessions: [],
  } as unknown as RlAccess,
  mintMock: vi.fn(),
}));
vi.mock("src/api/rl-training/rlAccess", () => ({
  useRlAccess: () => ({ data: rlAccessState.data, isLoading: false }),
}));
vi.mock("src/api/simulate-environments/rlAccess", async (importOriginal) => {
  const actual =
    await importOriginal<
      typeof import("src/api/simulate-environments/rlAccess")
    >();
  return {
    ...actual,
    mintRlTrainerKey: (...args: Parameters<typeof actual.mintRlTrainerKey>) =>
      rlAccessState.mintMock(...args),
  };
});

// useSdkUrls(): null on Future AGI Cloud, the install's URLs when self-hosted.
const sdkUrls = vi.hoisted(() => ({
  value: null as { apiUrl: string; tracesUrl: string } | null,
}));
vi.mock("src/hooks/useSdkUrls", () => ({
  useSdkUrls: () => sdkUrls.value,
}));

const ENV = { id: "6f1c2a90-env", name: "Refunds desk" };

const renderMenu = (
  props: Partial<Parameters<typeof RunSimulationMenu>[0]> = {},
) => {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <RunSimulationMenu
        env={ENV}
        canRun
        backed
        trials={3}
        onRunHere={vi.fn()}
        {...props}
      />
    </QueryClientProvider>,
  );
};

const openPanel = async () => {
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Run simulation" }));
  await user.click(screen.getByRole("menuitem", { name: /Run from code/ }));
  return {
    user,
    panel: await screen.findByRole("dialog", { name: "Run from code" }),
  };
};

const tabNames = (panel: HTMLElement) =>
  within(within(panel).getByRole("group", { name: "Run from" }))
    .getAllByRole("button")
    .map((b) => b.textContent);

describe("Run simulation ▾", () => {
  beforeEach(() => {
    capability.allowed = true;
    policyState.data = {
      max_run_credits: null,
      updated_at: null,
      can_edit: true,
      billing_active: true,
    };
  });

  it("starts the run from Run here", async () => {
    const onRunHere = vi.fn();
    renderMenu({ onRunHere });
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Run simulation" }));
    expect(onRunHere).not.toHaveBeenCalled();
    await user.click(screen.getByRole("menuitem", { name: /Run here/ }));
    expect(onRunHere).toHaveBeenCalledTimes(1);
  });

  it("offers Run from code only for a saved environment", async () => {
    renderMenu({ backed: false });
    await userEvent
      .setup()
      .click(screen.getByRole("button", { name: "Run simulation" }));
    expect(
      screen.getByRole("menuitem", { name: /Run from code/ }),
    ).toHaveAttribute("aria-disabled", "true");
  });

  it("is no longer listed as a UI-only feature", () => {
    expect(Object.keys(UI_ONLY_FEATURES)).not.toContain("runFromCode");
  });
});

describe("Run from code", () => {
  beforeEach(() => {
    capability.allowed = true;
    sdkUrls.value = null;
    policyState.data = {
      max_run_credits: null,
      updated_at: null,
      can_edit: true,
      billing_active: true,
    };
  });

  it("names a self-hosted install's API in both SDK setups", async () => {
    sdkUrls.value = {
      apiUrl: "https://fi.acme.test",
      tracesUrl: "https://otlp.acme.test",
    };
    renderMenu();
    const { user, panel } = await openPanel();
    await user.click(within(panel).getByRole("button", { name: "Python" }));
    expect(
      within(panel).getByText(
        /# export FI_BASE_URL="https:\/\/fi\.acme\.test"/,
      ),
    ).toBeVisible();
    await user.click(within(panel).getByRole("button", { name: "Node" }));
    expect(
      within(panel).getByText(
        /\/\/ export FI_BASE_URL="https:\/\/fi\.acme\.test"/,
      ),
    ).toBeVisible();
  });

  it("leaves the SDKs' default API alone on Cloud", async () => {
    renderMenu();
    const { user, panel } = await openPanel();
    expect(within(panel).queryByText(/FI_BASE_URL/)).toBeNull();
    await user.click(within(panel).getByRole("button", { name: "Python" }));
    expect(within(panel).queryByText(/FI_BASE_URL/)).toBeNull();
    await user.click(within(panel).getByRole("button", { name: "Node" }));
    expect(within(panel).queryByText(/FI_BASE_URL/)).toBeNull();
  });

  it("shows only the tabs a real client backs", async () => {
    renderMenu();
    const { panel } = await openPanel();
    expect(tabNames(panel)).toEqual([
      "CLI",
      "Python",
      "Node",
      "Scheduled CI",
      "Your agent (MCP)",
      "Improve",
      "Train externally",
    ]);
    for (const left of ["Environment release"])
      expect(within(panel).queryByRole("button", { name: left })).toBeNull();
  });

  it("shows the CLI dry-run with required --suite and never passes --max-credits, even with a workspace limit (OME-2209)", async () => {
    policyState.data.max_run_credits = 1300;
    renderMenu();
    const { panel } = await openPanel();
    expect(
      getCommand(
        panel,
        "fagi sim run --env 6f1c2a90-env --suite <suite-version-id> --trials 3 --dry-run",
      ),
    ).toBeVisible();
    expect(
      within(panel).getByText(
        "Find a suite version ID with: fagi sim suites list --env 6f1c2a90-env",
      ),
    ).toBeVisible();
    expect(
      getCommand(
        panel,
        "fagi sim run --env 6f1c2a90-env --suite <suite-version-id> --trials 3 --wait",
      ),
    ).toBeVisible();
    expect(within(panel).queryByText(/--max-credits/)).toBeNull();
    expect(within(panel).queryByText(/--estimate/)).toBeNull();
    expect(within(panel).queryByText(/estimate cost/i)).toBeNull();
    expect(
      within(panel).getByText(
        /workspace maximum of \$1,300\.00 per run applies/,
      ),
    ).toBeVisible();
  });

  it("emits only flags and arguments the published CLI and SDKs accept (OME-2209)", () => {
    for (const maxCredits of [null, 500]) {
      const input = { envId: "env-1", trials: 2, epochs: false, maxCredits };
      const steps = cliSteps(input);
      expect(steps[1].cmd).toBe(
        "fagi sim run --env env-1 --suite <suite-version-id> --trials 2 --dry-run",
      );
      expect(steps[2].cmd).toBe(
        "fagi sim run --env env-1 --suite <suite-version-id> --trials 2 --wait",
      );
      const text = steps
        .map((step) => `${step.title} ${step.body} ${step.cmd} ${step.hint ?? ""}`)
        .join("\n");
      expect(text).not.toMatch(/max-credits|max_credits/);
      expect(text).not.toMatch(/credit estimate|estimate cost/i);
      const python = pythonBlocks(input)[0].code;
      expect(python).toContain(
        'client.simulation.environments.run(env_id, trials=2)',
      );
      expect(python).not.toContain("max_credits");
      const node = nodeBlocks(input)[0].code;
      expect(node).not.toContain("max_credits");
    }
    expect(
      cliSteps({ envId: "env-1", trials: 2, epochs: false, maxCredits: 500 })[2]
        .body,
    ).toContain("The workspace maximum of $500.00 per run applies.");
  });

  it("puts the environment ID and the header's repeats into the Python code", async () => {
    renderMenu();
    const { user, panel } = await openPanel();
    await user.click(within(panel).getByRole("button", { name: "Python" }));
    expect(
      within(panel).getByText(/Needs futureagi 0\.9\.0 or later\./),
    ).toBeVisible();
    expect(
      within(panel).getByText(
        /env_id = "6f1c2a90-env"[\s\S]*environments\.run\(env_id, trials=3\)/,
      ),
    ).toBeVisible();
    expect(within(panel).getByText(/run_plan\(env_id\)/)).toBeVisible();
    expect(within(panel).getByText(/epochs\.launch\(/)).toBeVisible();
    // An Epoch starts only when the run has failing scenarios.
    expect(
      within(panel).getByText(/if targets:[\s\S]*epochs\.launch\(/),
    ).toBeVisible();
  });

  it("puts the environment ID and repeats into the Node code", async () => {
    renderMenu();
    const { user, panel } = await openPanel();
    await user.click(within(panel).getByRole("button", { name: "Node" }));
    expect(
      within(panel).getByText(
        /const envId = "6f1c2a90-env";[\s\S]*environments\.run\(envId, \{\s*trials: 3,\s*\}\)/,
      ),
    ).toBeVisible();
    expect(
      within(panel).getByText(/Needs @future-agi\/sdk 0\.4\.0 or later\./),
    ).toBeVisible();
  });

  it("lists the environment's Epochs with the real CLI", async () => {
    renderMenu();
    const { user, panel } = await openPanel();
    await user.click(within(panel).getByRole("button", { name: "Improve" }));
    expect(
      getCommand(panel, "fagi epoch run <run-id> --dry-run"),
    ).toBeVisible();
    expect(
      within(panel).getByText(
        /fagi api epoch list --environment-id 6f1c2a90-env/,
      ),
    ).toBeVisible();
    expect(
      within(panel).getByText(/Needs @future-agi\/cli 0\.3\.1 or later\./),
    ).toBeVisible();
  });

  it("uses concrete published versions in every visible tab's needs text", () => {
    for (const epochs of [true, false]) {
      for (const tab of visibleTabs(epochs)) {
        if (!tab.needs) continue;
        expect(tab.needs).toMatch(/\b\d+\.\d+\.\d+\s+or later\b/);
        expect(tab.needs).not.toMatch(/\b(after|unreleased|tbd)\b/i);
      }
    }
    expect(CLIENT_FIRST_WITH.python).toMatch(/^\d+\.\d+\.\d+$/);
    expect(CLIENT_FIRST_WITH.node).toMatch(/^\d+\.\d+\.\d+$/);
    expect(CLIENT_FIRST_WITH.cli).toMatch(/^\d+\.\d+\.\d+$/);
  });

  it("pins the required minimum client version in every copyable install command", async () => {
    renderMenu();
    const { user, panel } = await openPanel();
    const cliInstall = `${CLIENT_INSTALL.cli} && fagi auth login`;
    const tabs = [
      {
        tab: "CLI",
        needs: `Needs @future-agi/cli ${CLIENT_FIRST_WITH.cli} or later.`,
        install: cliInstall,
        commandBlock: true,
      },
      {
        tab: "Python",
        needs: `Needs futureagi ${CLIENT_FIRST_WITH.python} or later.`,
        install: `# ${CLIENT_INSTALL.python}`,
        commandBlock: false,
      },
      {
        tab: "Node",
        needs: `Needs @future-agi/sdk ${CLIENT_FIRST_WITH.node} or later.`,
        install: `// ${CLIENT_INSTALL.node}`,
        commandBlock: false,
      },
      {
        tab: "Improve",
        needs: `Needs @future-agi/cli ${CLIENT_FIRST_WITH.cli} or later.`,
        install: cliInstall,
        commandBlock: true,
      },
    ];
    for (const entry of tabs) {
      await user.click(within(panel).getByRole("button", { name: entry.tab }));
      expect(within(panel).getByText(entry.needs)).toBeVisible();
      if (entry.commandBlock) {
        expect(getCommand(panel, entry.install)).toBeVisible();
      } else {
        expect(
          within(panel).getByText(
            (_, el) =>
              el?.tagName === "PRE" &&
              (el.textContent ?? "").includes(entry.install),
          ),
        ).toBeVisible();
      }
    }
  });

  it("asks the coding agent about this environment and links the MCP setting", async () => {
    renderMenu();
    const { user, panel } = await openPanel();
    await user.click(
      within(panel).getByRole("button", { name: "Your agent (MCP)" }),
    );
    expect(
      within(panel).getByText(
        'Read run <run-id> of the "Refunds desk" environment and summarise what failed and why, then start an Epoch on its failures.',
      ),
    ).toBeVisible();
    expect(
      within(panel).getByRole("link", { name: "Settings → MCP Server" }),
    ).toHaveAttribute("href", paths.dashboard.settings.mcpServer);
  });

  it("reopens on the CLI tab after it was closed on another", async () => {
    renderMenu();
    const { user, panel } = await openPanel();
    await user.click(within(panel).getByRole("button", { name: "Node" }));
    await user.click(screen.getByRole("button", { name: "Close" }));
    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", { name: "Run from code" }),
      ).toBeNull(),
    );
    const again = (await openPanel()).panel;
    expect(within(again).getByRole("button", { name: "CLI" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it("leaves Epochs out where they are not allowed", async () => {
    capability.allowed = false;
    renderMenu();
    const { user, panel } = await openPanel();
    expect(tabNames(panel)).toEqual([
      "CLI",
      "Python",
      "Node",
      "Scheduled CI",
      "Your agent (MCP)",
      "Train externally",
    ]);
    await user.click(within(panel).getByRole("button", { name: "Python" }));
    expect(within(panel).queryByText(/epochs\.launch\(/)).toBeNull();
    await user.click(
      within(panel).getByRole("button", { name: "Your agent (MCP)" }),
    );
    expect(
      within(panel).getByText(/summarise what failed and why\.$/),
    ).toBeVisible();
  });

  it("shows served RL access details, mints a trainer key, and shows real Open Reward routes", async () => {
    rlAccessState.mintMock.mockReset();
    rlAccessState.mintMock.mockResolvedValueOnce({
      api_key: "fi_rl_test_api_key",
      secret_key: "fi_rl_test_secret_key",
      key_name: "rl-trainer-6f1c2a90",
      type: "rl_trainer",
    });

    renderMenu();
    const { user, panel } = await openPanel();
    await user.click(
      within(panel).getByRole("button", { name: "Train externally" }),
    );
    expect(within(panel).getByText("Locked for training")).toBeVisible();
    expect(within(panel).getByText("Train 12 · Test 8")).toBeVisible();
    expect(within(panel).getByText("refunds_desk_v1")).toBeVisible();
    expect(within(panel).getByText(/Open Reward base URL/i)).toBeVisible();
    expect(
      within(panel).getByText(/Checkpoints & deployment ownership/i),
    ).toBeVisible();

    await user.click(
      within(panel).getByRole("button", { name: /Mint RL trainer key/i }),
    );
    await waitFor(() =>
      expect(rlAccessState.mintMock).toHaveBeenCalledWith({
        keyName: expect.stringMatching(/^rl-trainer-6f1c2a90-[a-z0-9]+$/),
        environmentId: ENV.id,
      }),
    );
    const mintedSnippet = await within(panel).findByText(
      /FI_RL_API_KEY="fi_rl_test_api_key"/,
    );
    expect(mintedSnippet).toBeVisible();
    const blockedContainer = mintedSnippet.closest(".ph-no-capture");
    expect(blockedContainer).not.toBeNull();
    expect(blockedContainer).toHaveAttribute("data-sentry-block");
  });

  it("gives every mint its own key name, so a second mint for the same environment does not collide", async () => {
    rlAccessState.mintMock.mockReset();
    rlAccessState.mintMock.mockResolvedValue({
      api_key: "fi_rl_test_api_key",
      secret_key: "fi_rl_test_secret_key",
      type: "rl_trainer",
    });

    renderMenu();
    const { user, panel } = await openPanel();
    await user.click(
      within(panel).getByRole("button", { name: "Train externally" }),
    );
    const mint = within(panel).getByRole("button", {
      name: /Mint RL trainer key/i,
    });
    await user.click(mint);
    await waitFor(() =>
      expect(rlAccessState.mintMock).toHaveBeenCalledTimes(1),
    );
    await waitFor(() => expect(mint).toBeEnabled());
    await user.click(mint);
    await waitFor(() =>
      expect(rlAccessState.mintMock).toHaveBeenCalledTimes(2),
    );

    const [first, second] = rlAccessState.mintMock.mock.calls.map(
      ([params]) => (params as { keyName: string }).keyName,
    );
    expect(first).toMatch(/^rl-trainer-6f1c2a90-/);
    expect(second).toMatch(/^rl-trainer-6f1c2a90-/);
    expect(second).not.toBe(first);
  });

  it("shows the server's reason when minting a trainer key fails", async () => {
    rlAccessState.mintMock.mockReset();
    rlAccessState.mintMock.mockRejectedValueOnce({
      status: false,
      code: "bad_request",
      message: "Key name already exists.",
      statusCode: 400,
    });

    renderMenu();
    const { user, panel } = await openPanel();
    await user.click(
      within(panel).getByRole("button", { name: "Train externally" }),
    );
    await user.click(
      within(panel).getByRole("button", { name: /Mint RL trainer key/i }),
    );
    expect(
      await within(panel).findByText(
        "Could not mint an RL trainer key: Key name already exists.",
      ),
    ).toBeVisible();
  });

  it("generates Open Reward Python example using real front-door routes and SSE reward parsing", () => {
    const snippet = openRewardExample({
      baseUrl: "https://api.futureagi.com/simulate/api/rl/v1/",
      envName: "refunds_desk_v1",
    });
    expect(snippet).toContain("/create_session");
    expect(snippet).toContain("X-Deployment");
    expect(snippet).toContain("X-Session-ID");
    expect(snippet).toContain("/tasks");
    expect(snippet).toContain('"split": "train"');
    expect(snippet).toContain("/create");
    expect(snippet).toContain("/task_tools");
    expect(snippet).toContain("/call");
    expect(snippet).toContain('end_event["output"]["reward"]');
    expect(snippet).toContain("/delete");
    expect(snippet).toContain("/delete_session");
    expect(snippet).not.toContain("/environments/");
    expect(snippet).not.toContain("/tools/call");
    expect(snippet).not.toContain("/finish");
  });

  it("shows a scheduled CI recipe over REST endpoints that exist", async () => {
    renderMenu();
    const { user, panel } = await openPanel();
    await user.click(
      within(panel).getByRole("button", { name: "Scheduled CI" }),
    );
    const workflow = within(panel).getByText(
      (_, el) =>
        el?.tagName === "PRE" &&
        (el.textContent ?? "").startsWith("name: Scheduled simulation"),
    );
    const text = workflow.textContent ?? "";
    expect(text).toContain('- cron: "0 6 * * *"');
    expect(text).toContain(`FI_BASE_URL: ${CLOUD_API_URL}`);
    expect(text).toContain("ENV_ID: 6f1c2a90-env");
    expect(text).toContain("ENV_VERSION_ID: <environment-version-id>");
    expect(text).toContain(`PASS_THRESHOLD: ${CI_PASS_THRESHOLD}`);
    expect(text).toContain(
      '"$FI_BASE_URL/simulate/api/harness-environments/$ENV_ID/run/"',
    );
    expect(text).toContain(
      '-H "Idempotency-Key: gha-${{ github.run_id }}-${{ github.run_attempt }}"',
    );
    expect(text).toContain(
      '\\"environment_version_id\\": \\"$ENV_VERSION_ID\\"',
    );
    expect(text).toContain("/simulate/v3/test-executions/$RUN_ID/calls/");
    expect(text).toContain("FI_API_KEY: ${{ secrets.FI_API_KEY }}");
    expect(text).toContain("exit !(rate >= min)");
    // Only the REST API: no client flags that the CLI does not have.
    expect(text).not.toMatch(/\bfagi\b/);
    expect(
      within(panel).getByText(
        (_, el) =>
          el?.tagName === "PRE" &&
          (el.textContent ?? "").includes(
            "/simulate/api/harness-environments/6f1c2a90-env/suite-schedules/",
          ),
      ),
    ).toBeVisible();
  });

  it("points the CI recipe at a self-hosted install and its credit limit", () => {
    const [workflow] = ciBlocks({
      envId: "env-1",
      trials: 2,
      epochs: false,
      sdkUrls: { apiUrl: "https://fi.acme.test", tracesUrl: "" },
      maxCredits: 500,
    });
    expect(workflow.code).toContain("FI_BASE_URL: https://fi.acme.test");
    expect(workflow.code).toContain('{\\"trials\\": 2,');
    expect(workflow.code).toContain('\\"max_credits\\": 500}');
    // The limit is in $1.00 credits, which the API reads only when told so.
    expect(workflow.code).toContain(
      '-H "Content-Type: application/json" \\\n' +
        '            -H "X-FI-Credit-Unit: usd_1" \\\n' +
        '            -d "{',
    );
  });

  it("names no credit unit in the CI recipe without a credit limit", () => {
    const [workflow] = ciBlocks({ envId: "env-1", trials: 2, epochs: false });
    expect(workflow.code).toContain(
      '-H "Content-Type: application/json" \\\n            -d "{',
    );
    expect(workflow.code).not.toContain("X-FI-Credit-Unit");
  });
});
