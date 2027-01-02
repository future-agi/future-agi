import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import { HOST_API } from "src/config-global";
import { RL_COPY } from "../rl.constants";

const state = { canEdit: true, canUnlockVersion: true };
const unlocked = [];
const support = { current: { isPending: true } };
const created = { key: undefined };
const createdScopes = [];

vi.mock("src/api/simulate-environments/versions", () => ({
  useLockVersion: () => ({ isPending: false, mutate: vi.fn() }),
  useUnlockVersion: () => ({
    isPending: false,
    mutate: (variables) => unlocked.push(variables),
  }),
}));
vi.mock("src/api/rl-training/support", () => ({
  useRlSupport: () => support.current,
}));
vi.mock("src/api/rl-training/trainerKey", () => ({
  useCreateTrainerKey: () => ({
    isPending: false,
    mutateAsync: async (variables) => {
      createdScopes.push(variables);
      return created.key;
    },
  }),
}));
vi.mock("../../../hooks/useSimulationAccess", () => ({
  default: () => ({ ...state, canRun: true }),
}));

const { default: RlTrainingGuide } = await import("../RlTrainingGuide");

const ENV = { id: "env-1", name: "Airline Rebooking Assistant" };
const ACCESS = {
  locked: true,
  lock: {
    id: "active",
    label: "2026.12.1",
    lockedAt: "2026-12-11T08:00:00Z",
    trainTasks: 12,
    testTasks: 4,
    envName: "airline",
    modelEnvName: "airline",
    baseUrl: "https://rl.example.test",
    rewardVersion: "futureagi.reward.v1",
  },
  trainerKey: null,
};
const lockedVersion = (id, label, unlockedAt = null) => ({
  id,
  label,
  environmentLabel: "v3",
  suiteLabel: "v5",
  lockedAt: "2026-12-10T08:00:00Z",
  unlockedAt,
});
// An earlier lock with the same label, already unlocked, comes first.
const VERSIONS = {
  environment: [],
  suite: [],
  lockedVersions: [
    lockedVersion("old", "2026.12.1", "2026-12-09T08:00:00Z"),
    lockedVersion("active", "2026.12.1"),
  ],
};

const onGo = vi.fn();
const renderGuide = (access = ACCESS, preview = { canLock: false }) =>
  render(
    <RlTrainingGuide
      env={ENV}
      access={access}
      versions={VERSIONS}
      preview={preview}
      onGo={onGo}
    />,
  );

beforeEach(() => {
  state.canEdit = true;
  state.canUnlockVersion = true;
  unlocked.length = 0;
  createdScopes.length = 0;
  support.current = { isPending: true };
  onGo.mockClear();
});

describe("RlTrainingGuide", () => {
  it("unlocks the lock rl-access names, not an earlier one with its label", async () => {
    renderGuide();
    expect(
      screen.getByText("Trains on 2026.12.1, locked Dec 11"),
    ).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Unlock" }));
    expect(screen.getByRole("dialog")).toHaveTextContent(
      "If training runs are running on it, they stop, and their attempts still running end Not scored.",
    );
    await userEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: "Unlock versions",
      }),
    );

    expect(unlocked).toEqual([{ lockedVersionId: "active" }]);
  });

  it("names the split a lock freezes", async () => {
    renderGuide(
      { locked: false, lock: null },
      { canLock: true, train: 12, test: 4 },
    );

    await userEvent.click(
      screen.getByRole("button", { name: "Lock versions" }),
    );
    expect(screen.getByRole("dialog")).toHaveTextContent("Train 12 · Test 4.");
  });

  it("shows the RL address rl-access sends as the endpoint", () => {
    renderGuide();

    expect(screen.getByText("https://rl.example.test")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Agent hosted with us" }),
    ).toBeInTheDocument();
  });

  it("shows a viewer no unlock or key controls", () => {
    state.canEdit = false;
    state.canUnlockVersion = false;
    renderGuide();

    expect(screen.queryByRole("button", { name: "Unlock" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Create key" })).toBeNull();
    expect(screen.queryByRole("combobox")).toBeNull();
  });

  it("sends a refused lock to the checks, with a reason when the refusal has no message", async () => {
    renderGuide(
      { locked: false, lock: null },
      { canLock: false, refusal: null },
    );

    expect(
      screen.getByText("These versions can't be locked yet."),
    ).toBeInTheDocument();
    expect(screen.getByText("Shows once you lock versions")).toBeVisible();
    await userEvent.click(screen.getByRole("button", { name: "View checks" }));
    expect(onGo).toHaveBeenCalledWith("overview");
  });

  it("still offers Lock when trainer sessions can't run, and leaves the unlocked outside cell to support/", async () => {
    const { supportFromApi } = await vi.importActual(
      "src/api/rl-training/support",
    );
    const { supportFixture } = await import(
      "src/sections/simulate/environments/workspace/rl/__tests__/fixtures/support"
    );
    support.current = {
      isPending: false,
      data: supportFromApi(supportFixture.unknown),
    };
    renderGuide(
      {
        locked: false,
        lock: null,
        rlAvailable: false,
        unavailableReason: "Voice environments can't run trainer sessions.",
      },
      { canLock: true },
    );

    expect(
      screen.getByRole("button", { name: "Lock versions" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(
        "Not supported. Voice environments can't run trainer sessions.",
      ),
    ).toBeNull();
  });

  it("keeps Unlock in the lock box and says why under your agent outside when a locked env can't run trainers", async () => {
    const { supportFromApi } = await vi.importActual(
      "src/api/rl-training/support",
    );
    const { supportFixture } = await import(
      "src/sections/simulate/environments/workspace/rl/__tests__/fixtures/support"
    );
    support.current = {
      isPending: false,
      data: supportFromApi(supportFixture.unknown),
    };
    renderGuide({ ...ACCESS, rlAvailable: false, unavailableReason: null });

    expect(screen.getByRole("button", { name: "Unlock" })).toBeInTheDocument();
    expect(
      screen.getByText(
        "Not supported. RL training isn't available for this environment.",
      ),
    ).toBeInTheDocument();
  });

  it("says the outside agent's unplayable list isn't known until its first session", async () => {
    const { supportFromApi } = await vi.importActual(
      "src/api/rl-training/support",
    );
    const { supportFixture } = await import(
      "src/sections/simulate/environments/workspace/rl/__tests__/fixtures/support"
    );
    support.current = {
      isPending: false,
      data: supportFromApi(supportFixture.unknown),
    };
    renderGuide();

    expect(
      screen.getByText(
        "Which scenarios your own agent can't play shows after its first training session.",
      ),
    ).toBeInTheDocument();
    // Held-out is on here, so step 5 keeps its snippet.
    expect(screen.getAllByText(/\/evaluations/).length).toBeGreaterThan(0);
  });

  it("says why held-out is off in place of its snippet", async () => {
    const { supportFromApi } = await vi.importActual(
      "src/api/rl-training/support",
    );
    const { supportFixture } = await import(
      "src/sections/simulate/environments/workspace/rl/__tests__/fixtures/support"
    );
    support.current = {
      isPending: false,
      data: supportFromApi(supportFixture.heldOutOff),
    };
    renderGuide();

    expect(
      screen.getByText(
        "Held-out evaluation is turned off for this environment.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/\/evaluations/)).toBeNull();
  });

  it("says once when the ways to train can't load", () => {
    support.current = {
      isPending: false,
      isLoadingError: true,
      refetch: vi.fn(),
    };
    renderGuide();

    expect(screen.getAllByRole("button", { name: "Try again" })).toHaveLength(
      1,
    );
  });

  it("fills a new key into the commands, never the masked one", async () => {
    created.key = {
      apiKey: "fi-api-full",
      secretKey: "fi-secret-full",
      maskedApiKey: "fi-a****full",
      maskedSecretKey: "fi-s****full",
    };
    renderGuide();
    await userEvent.click(screen.getByRole("button", { name: "Create key" }));
    await userEvent.click(await screen.findByRole("button", { name: "Done" }));
    expect(
      screen.getByText(
        (_, el) =>
          el?.tagName === "PRE" &&
          el.textContent ===
            [
              'export FI_API_KEY="fi-api-full"',
              'export FI_SECRET_KEY="fi-secret-full"',
              `export FI_BASE_URL="${HOST_API}"`,
            ].join("\n"),
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/fi-s\*{4}full|fi-a\*{4}full/)).toBeNull();

    // Another scope isn't what the key was made for: back to placeholders.
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await userEvent.click(
      screen.getByRole("combobox", { name: "New key works on" }),
    );
    await userEvent.click(
      await screen.findByRole("option", { name: /^Only / }),
    );
    expect(screen.queryByText(/fi-api-full/)).toBeNull();
    expect(screen.getByText(/FI_API_KEY="<api key>"/)).toBeInTheDocument();

    // Back to the first scope: its key is kept.
    await userEvent.click(
      screen.getByRole("combobox", { name: "New key works on" }),
    );
    await userEvent.click(
      await screen.findByRole("option", { name: /^All RL/ }),
    );
    expect(screen.getByText(/FI_API_KEY="fi-api-full"/)).toBeInTheDocument();
  });

  it("says where the key there is works, whatever scope the next key gets", async () => {
    renderGuide({
      ...ACCESS,
      trainerKey: { maskedApiKey: "a1b2****c3d4", scope: "environment" },
    });
    expect(screen.getByText("a1b2****c3d4")).toBeInTheDocument();
    const worksOn = `Works only on ${ENV.name}`;
    expect(screen.getByText(worksOn)).toBeInTheDocument();
    expect(
      screen.getByRole("combobox", { name: "New key works on" }),
    ).toHaveTextContent("All RL environments in this workspace");
    await userEvent.click(
      screen.getByRole("combobox", { name: "New key works on" }),
    );
    await userEvent.click(
      await screen.findByRole("option", { name: /^Only / }),
    );
    expect(screen.getByText(worksOn)).toBeInTheDocument();
  });

  it("allows creating a workspace key when unlocked, and gates environment-scoped keys on Lock versions first", async () => {
    created.key = {
      apiKey: "fi-ws-api",
      secretKey: "fi-ws-secret",
    };
    renderGuide({ locked: false, lock: null, trainerKey: null });

    const createBtn = screen.getByRole("button", { name: "Create key" });
    expect(createBtn).toBeEnabled();

    await userEvent.click(createBtn);
    expect(createdScopes).toEqual([{ scope: "workspace" }]);
    await userEvent.click(await screen.findByRole("button", { name: "Done" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.getByText(/FI_API_KEY="fi-ws-api"/)).toBeInTheDocument();

    await userEvent.click(
      screen.getByRole("combobox", { name: "New key works on" }),
    );
    await userEvent.click(
      await screen.findByRole("option", { name: /^Only / }),
    );

    const gatedBtn = screen.getByRole("button", { name: "Create key" });
    expect(gatedBtn).toBeDisabled();
    await userEvent.hover(gatedBtn.parentElement);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      RL_COPY.key.lockFirst,
    );
  });
});
