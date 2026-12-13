import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import {
  render,
  screen,
  userEvent,
  waitFor,
  within,
} from "src/utils/test-utils";

import { paths } from "src/routes/paths";

import { UI_ONLY_FEATURES } from "../../../uiOnlyFeatures";
import RunSimulationMenu from "../RunSimulationMenu";
import { cliSteps, nodeBlocks, pythonBlocks } from "../runFromCode";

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
      "Your agent (MCP)",
      "Improve",
      "Train externally",
    ]);
    for (const left of ["CI", "Environment release"])
      expect(within(panel).queryByRole("button", { name: left })).toBeNull();
  });

  it("shows CLI dry-run estimate with required --suite and includes --max-credits when a limit is configured", async () => {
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
        "fagi sim run --env 6f1c2a90-env --suite <suite-version-id> --trials 3 --max-credits 1300 --wait",
      ),
    ).toBeVisible();
    expect(within(panel).queryByText(/--estimate/)).toBeNull();
  });

  it("omits --max-credits when no limit is set and always requires --suite", () => {
    const steps = cliSteps({
      envId: "env-1",
      trials: 2,
      epochs: false,
      maxCredits: null,
    });
    expect(steps[1].cmd).toBe(
      "fagi sim run --env env-1 --suite <suite-version-id> --trials 2 --dry-run",
    );
    expect(steps[2].cmd).toBe(
      "fagi sim run --env env-1 --suite <suite-version-id> --trials 2 --wait",
    );
    const withCap = cliSteps({
      envId: "env-1",
      trials: 2,
      epochs: false,
      maxCredits: 500,
    });
    expect(withCap[2].cmd).toBe(
      "fagi sim run --env env-1 --suite <suite-version-id> --trials 2 --max-credits 500 --wait",
    );
    expect(
      pythonBlocks({
        envId: "env-1",
        trials: 2,
        epochs: false,
        maxCredits: 500,
      })[0].code,
    ).toContain("max_credits=500");
    expect(
      nodeBlocks({
        envId: "env-1",
        trials: 2,
        epochs: false,
        maxCredits: 500,
      })[0].code,
    ).toContain("max_credits: 500");
  });

  it("puts the environment ID and the header's repeats into the Python code", async () => {
    renderMenu();
    const { user, panel } = await openPanel();
    await user.click(within(panel).getByRole("button", { name: "Python" }));
    expect(
      within(panel).getByText(
        /Needs the futureagi Python SDK release after 0\.8\.1/,
      ),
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
      within(panel).getByText(
        /Needs the @future-agi\/sdk release after 0\.3\.1/,
      ),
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
      within(panel).getByText(/Needs @future-agi\/cli 0\.3\.1 or later/),
    ).toBeVisible();
  });

  it("enforces client requirements in every copyable install", async () => {
    renderMenu();
    const { user, panel } = await openPanel();
    const cliInstall =
      'npm install -g "@future-agi/cli@>=0.3.1" && fagi auth login';
    const tabs = [
      {
        tab: "CLI",
        needs: "Needs @future-agi/cli 0.3.1 or later.",
        install: cliInstall,
      },
      {
        tab: "Python",
        needs: "Needs the futureagi Python SDK release after 0.8.1.",
        install: '# pip install --upgrade "futureagi>0.8.1"',
      },
      {
        tab: "Node",
        needs: "Needs the @future-agi/sdk release after 0.3.1.",
        install: '// npm install "@future-agi/sdk@>0.3.1"',
      },
      {
        tab: "Improve",
        needs: "Needs @future-agi/cli 0.3.1 or later.",
        install: cliInstall,
      },
    ];
    for (const { tab, needs, install } of tabs) {
      await user.click(within(panel).getByRole("button", { name: tab }));
      expect(within(panel).getByText(needs)).toBeVisible();
      // Every install line in the tab's code blocks, as it is copied.
      const installs = within(panel)
        .getAllByText((_, el) => el?.tagName === "PRE")
        .flatMap((pre) => (pre.textContent ?? "").split("\n"))
        .filter((line) => /\b(pip|npm) install\b/.test(line));
      expect(installs).toEqual([install]);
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

  it("shows Open Reward external training details and checkpoint ownership on the Train externally tab", async () => {
    renderMenu();
    const { user, panel } = await openPanel();
    await user.click(
      within(panel).getByRole("button", { name: "Train externally" }),
    );
    expect(within(panel).getByText(/Open Reward base URL/i)).toBeVisible();
    expect(
      within(panel).getByRole("button", { name: /Mint RL trainer key/i }),
    ).toBeVisible();
    expect(
      within(panel).getByText(/Checkpoints & deployment ownership/i),
    ).toBeVisible();
  });
});
