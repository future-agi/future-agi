import { beforeEach, describe, expect, it, vi } from "vitest";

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

const capability = vi.hoisted(() => ({ allowed: true }));
vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: { FIX_MY_AGENT: "fix_my_agent" },
  useFeatureAllowed: () => ({ allowed: capability.allowed }),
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
) =>
  render(
    <RunSimulationMenu
      env={ENV}
      canRun
      backed
      trials={3}
      onRunHere={vi.fn()}
      {...props}
    />,
  );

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
  });

  it("names a self-hosted install's API in both SDK setups", async () => {
    sdkUrls.value = {
      apiUrl: "https://fi.acme.test",
      tracesUrl: "https://otlp.acme.test",
    };
    renderMenu();
    const { user, panel } = await openPanel();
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
    const { panel } = await openPanel();
    expect(within(panel).queryByText(/FI_BASE_URL/)).toBeNull();
  });

  it("shows only the tabs a real client backs", async () => {
    renderMenu();
    const { panel } = await openPanel();
    expect(tabNames(panel)).toEqual([
      "Python",
      "Node",
      "Your agent (MCP)",
      "Improve",
    ]);
    for (const left of ["CLI", "CI", "Environment release"])
      expect(within(panel).queryByRole("button", { name: left })).toBeNull();
  });

  it("puts the environment ID and the header's repeats into the Python code", async () => {
    renderMenu();
    const { panel } = await openPanel();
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
      within(panel).getByText("fagi epoch run <run-id> --dry-run"),
    ).toBeVisible();
    expect(
      within(panel).getByText(
        /fagi api epoch list --environment-id 6f1c2a90-env/,
      ),
    ).toBeVisible();
    expect(
      within(panel).getByText(/Needs @future-agi\/cli 0\.3\.0 or later/),
    ).toBeVisible();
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

  it("reopens on the Python tab after it was closed on another", async () => {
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
    expect(
      within(again).getByRole("button", { name: "Python" }),
    ).toHaveAttribute("aria-pressed", "true");
  });

  it("leaves Epochs out where they are not allowed", async () => {
    capability.allowed = false;
    renderMenu();
    const { user, panel } = await openPanel();
    expect(tabNames(panel)).toEqual(["Python", "Node", "Your agent (MCP)"]);
    expect(within(panel).queryByText(/epochs\.launch\(/)).toBeNull();
    await user.click(
      within(panel).getByRole("button", { name: "Your agent (MCP)" }),
    );
    expect(
      within(panel).getByText(/summarise what failed and why\.$/),
    ).toBeVisible();
  });
});
