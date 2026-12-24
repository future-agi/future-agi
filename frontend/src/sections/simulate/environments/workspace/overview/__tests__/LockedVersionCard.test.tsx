import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

import type {
  HarnessLockPreviewApi,
  HarnessLockedVersionApi,
} from "src/generated/api-contracts/api.schemas";
import type { LockedVersion, VersionPair } from "../LockedVersionCard";

// A version row as the read sends it, with only the fields the card reads.
interface PieceRow {
  id: string;
  label: string;
  status: string;
  is_default: boolean;
  source?: { repository: string; ref: string; commit_sha: string };
}

// The versions read's body, with only the fields the card reads. It carries no
// lock preview: the card reads that from versions/lock-preview/.
interface VersionsBody {
  agent: PieceRow[];
  environment: PieceRow[];
  suite: PieceRow[];
  locked_versions: HarnessLockedVersionApi[];
}

// What the server answered for each read.
interface Answer {
  versions: VersionsBody | undefined;
  preview: HarnessLockPreviewApi | undefined;
}

// What the server answered, and what each action got.
const state: {
  server: Answer;
  canUnlockVersion: boolean;
  canEdit: boolean;
  versionsError: boolean;
  lockError: boolean;
  versionsFetching: boolean;
  lockFetching: boolean;
  refetchVersions: ReturnType<typeof vi.fn>;
  refetchLock: ReturnType<typeof vi.fn>;
  lockPending: boolean;
  unlockPending: boolean;
} = {
  server: { versions: undefined, preview: undefined },
  canUnlockVersion: true,
  canEdit: true,
  versionsError: false,
  lockError: false,
  versionsFetching: false,
  lockFetching: false,
  refetchVersions: vi.fn(),
  refetchLock: vi.fn(),
  lockPending: false,
  unlockPending: false,
};
// The env ids each read was asked for.
const asked: { versions: string[]; preview: string[] } = {
  versions: [],
  preview: [],
};
const calls: {
  lock: VersionPair[];
  unlock: { lockedVersionId: LockedVersion["id"] }[];
} = {
  lock: [],
  unlock: [],
};

vi.mock("src/api/simulate-environments/versions", async () => {
  const actual = await vi.importActual<
    typeof import("src/api/simulate-environments/versions")
  >("src/api/simulate-environments/versions");
  return {
    ...actual,
    useEnvironmentVersions: vi.fn((envId: string) => {
      asked.versions.push(envId);
      const body = state.server.versions;
      return {
        data: body ? actual.toVersions(body) : undefined,
        isError: state.versionsError,
        isFetching: state.versionsFetching,
        refetch: state.refetchVersions,
      };
    }),
    useLockPreview: vi.fn((envId: string) => {
      asked.preview.push(envId);
      const body = state.server.preview;
      return {
        data: body ? actual.lockFromApi(body) : undefined,
        isError: state.lockError,
        isFetching: state.lockFetching,
        refetch: state.refetchLock,
      };
    }),
    useLockVersion: vi.fn(() => ({
      isPending: state.lockPending,
      mutate: (variables: VersionPair) => calls.lock.push(variables),
    })),
    useUnlockVersion: vi.fn(() => ({
      isPending: state.unlockPending,
      mutate: (variables: { lockedVersionId: string }) =>
        calls.unlock.push(variables),
    })),
  };
});
vi.mock("../../../hooks/useSimulationAccess", () => ({
  default: () => ({
    canEdit: state.canEdit,
    canRun: true,
    canUnlockVersion: state.canUnlockVersion,
  }),
}));

const { default: LockedVersionCard } = await import("../LockedVersionCard");
const { versionLine } = await import("../overview.constants");
const { lockFromApi } = await import("src/api/simulate-environments/versions");

const piece = (id: string, label: string): PieceRow => ({
  id,
  label,
  status: "active",
  is_default: true,
});
const LOCKED_VERSION: HarnessLockedVersionApi = {
  id: "rel-1",
  label: "2026.11.1",
  environment_version_id: "env-3",
  environment_label: "v3",
  suite_version_id: "suite-5",
  suite_label: "v5",
  locked_at: "2026-11-25T08:00:00Z",
  locked_by: { id: "u", name: "Kartik" },
  unlocked_at: null,
  unlocked_by: null,
  train: 54,
  test: 14,
  ready_release: null,
  comparable_with_ready: null,
};
const answer = ({
  lockedVersions = [],
  lock = {},
}: {
  lockedVersions?: HarnessLockedVersionApi[];
  lock?: Partial<HarnessLockPreviewApi>;
} = {}): Answer => ({
  versions: {
    agent: [
      {
        ...piece("agent-4", "v4"),
        source: {
          repository: "acme/support-bot",
          ref: "main",
          commit_sha: "a1b2c3d4e5f6",
        },
      },
    ],
    environment: [piece("env-3", "v3")],
    suite: [piece("suite-5", "v5")],
    locked_versions: lockedVersions,
  },
  preview: {
    environment_version_id: "env-3",
    suite_version_id: "suite-5",
    proved: false,
    can_lock: true,
    refusal: null,
    train: 54,
    test: 14,
    test_target: 14,
    ready_release: null,
    comparable_with_ready: null,
    ...lock,
  },
});

// A newer default pair than the one answer() starts on.
const NEWER_PAIR = {
  environment_version_id: "env-4",
  suite_version_id: "suite-6",
};
const older = (row: PieceRow): PieceRow => ({ ...row, is_default: false });
// The versions read once the default moved to NEWER_PAIR; the old pair stays listed.
const movedTo = (server: Answer): Answer => ({
  ...server,
  versions: server.versions && {
    ...server.versions,
    environment: [piece("env-4", "v4"), older(piece("env-3", "v3"))],
    suite: [piece("suite-6", "v6"), older(piece("suite-5", "v5"))],
  },
});

beforeEach(() => {
  state.server = answer();
  state.canUnlockVersion = true;
  state.canEdit = true;
  state.versionsError = false;
  state.lockError = false;
  state.versionsFetching = false;
  state.lockFetching = false;
  state.refetchVersions = vi.fn();
  state.refetchLock = vi.fn();
  state.lockPending = false;
  state.unlockPending = false;
  calls.lock.length = 0;
  calls.unlock.length = 0;
  asked.versions.length = 0;
  asked.preview.length = 0;
});

describe("LockedVersionCard", () => {
  it("states the version line", () => {
    render(<LockedVersionCard envId="env" />);

    expect(
      screen.getByText(
        "agent v4 · acme/support-bot@main · a1b2c3d · environment v3 · scenarios v5",
      ),
    ).toBeInTheDocument();
  });

  it("offers the lock with the splits it would get", async () => {
    render(<LockedVersionCard envId="env" />);

    // The title names the default pair the lock would freeze.
    expect(
      screen.getByText("Lock environment v3, scenarios v5"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Lock these versions to freeze their scenarios, splits and scorer environment.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("Ready")).toBeInTheDocument();
    expect(screen.getByText("Not proved")).toBeInTheDocument();
    expect(
      screen.getByText("Train 54 · Test 14 scenarios once locked."),
    ).toBeInTheDocument();

    await userEvent.click(
      screen.getByRole("button", { name: "Lock versions" }),
    );
    const dialog = screen.getByRole("dialog");
    expect(
      within(dialog).getByText("Lock environment v3, scenarios v5?"),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByText(
        "The scenarios, their train and test splits and the scorer environment freeze. Each scenario keeps its split in every later lock. Edits make a new, unlocked version. A locked environment cannot be deleted until an admin unlocks it.",
      ),
    ).toBeInTheDocument();
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Lock versions" }),
    );

    expect(calls.lock).toEqual([
      { environmentVersionId: "env-3", suiteVersionId: "suite-5" },
    ]);
  });

  it("locks the pair that opened the dialog, even if the default moved since", async () => {
    const { rerender } = render(<LockedVersionCard envId="env" />);
    await userEvent.click(
      screen.getByRole("button", { name: "Lock versions" }),
    );

    // Both reads refresh behind the open dialog with a newer default pair.
    state.server = movedTo(answer({ lock: NEWER_PAIR }));
    rerender(<LockedVersionCard envId="env" />);
    // The dialog still names the pair it opened on.
    expect(
      within(screen.getByRole("dialog")).getByText(
        "Lock environment v3, scenarios v5?",
      ),
    ).toBeInTheDocument();
    await userEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: "Lock versions",
      }),
    );

    expect(calls.lock).toEqual([
      { environmentVersionId: "env-3", suiteVersionId: "suite-5" },
    ]);
  });

  it("names the pair it locks when the two reads disagree", async () => {
    // The preview already answers the newer pair; the versions read still
    // names the older default.
    const server = answer({ lock: NEWER_PAIR });
    state.server = {
      ...server,
      versions: server.versions && {
        ...server.versions,
        environment: [piece("env-3", "v3"), older(piece("env-4", "v4"))],
        suite: [piece("suite-5", "v5"), older(piece("suite-6", "v6"))],
      },
    };

    render(<LockedVersionCard envId="env" />);
    await userEvent.click(
      screen.getByRole("button", { name: "Lock versions" }),
    );

    // The dialog names the pair the POST sends, not the versions read's default.
    const dialog = screen.getByRole("dialog");
    expect(
      within(dialog).getByText("Lock environment v4, scenarios v6?"),
    ).toBeInTheDocument();
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Lock versions" }),
    );
    expect(calls.lock).toEqual([
      { environmentVersionId: "env-4", suiteVersionId: "suite-6" },
    ]);
  });

  it("says why it can't lock, in one sentence, with the fix", async () => {
    state.server = answer({
      lock: {
        can_lock: false,
        refusal: {
          code: "lock_too_few_test",
          message: "Add scenarios to lock: a test split needs at least 4.",
        },
        train: 7,
        test: 3,
      },
    });

    const onGo = vi.fn();
    render(<LockedVersionCard envId="env" onGo={onGo} />);

    expect(screen.getByText("Can't lock yet")).toBeInTheDocument();
    expect(
      screen.getByText("Add scenarios to lock: a test split needs at least 4."),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Lock versions" }),
    ).toBeDisabled();
    await userEvent.click(
      screen.getByRole("button", { name: "Add scenarios" }),
    );
    expect(onGo).toHaveBeenCalledWith("scenarios");
  });

  it("offers no action when the build, not the suite, is the reason", () => {
    state.server = answer({
      lock: {
        can_lock: false,
        refusal: {
          code: "lock_not_ready",
          message:
            "This environment is building or its last build failed. Lock it once a build finishes.",
        },
      },
    });

    render(<LockedVersionCard envId="env" onGo={vi.fn()} />);

    expect(
      screen.queryByRole("button", { name: "Add scenarios" }),
    ).not.toBeInTheDocument();
  });

  it("keeps the lock from someone who can't edit, and says why", async () => {
    state.canEdit = false;

    render(<LockedVersionCard envId="env" />);

    expect(
      screen.getByRole("button", { name: "Lock versions" }),
    ).toBeDisabled();
    await userEvent.tab();
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "You don't have permission to lock versions.",
    );
  });

  it("shows a locked version with its splits, and an admin can unlock it", async () => {
    state.server = answer({
      lockedVersions: [LOCKED_VERSION],
      lock: { can_lock: false, proved: true },
    });

    render(<LockedVersionCard envId="env" />);

    expect(
      screen.getByText("Locked: environment v3, scenarios v5"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Edits make a new, unlocked version."),
    ).toBeInTheDocument();
    // The title already says Locked: a locked card shows no status badge.
    expect(screen.queryByText("Locked")).not.toBeInTheDocument();
    expect(screen.getByText("Passed")).toBeInTheDocument();
    expect(
      screen.getByText(
        /^Lock 2026\.11\.1 · .+ · Train 54 · Test 14 scenarios · scorer environment v3$/,
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Lock versions" }),
    ).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Unlock" }));
    const dialog = screen.getByRole("dialog");
    expect(
      within(dialog).getByText("Unlock environment v3, scenarios v5?"),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByText(
        "Lock 2026.11.1 is kept and its scores stay. If training runs are running on it, they stop, and their attempts still running end Not scored. Each scenario keeps its train and test split.",
      ),
    ).toBeInTheDocument();
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Unlock versions" }),
    );

    expect(calls.unlock).toEqual([{ lockedVersionId: "rel-1" }]);
  });

  it("hides Unlock from a member", () => {
    state.canUnlockVersion = false;
    state.server = answer({
      lockedVersions: [LOCKED_VERSION],
      lock: { can_lock: false },
    });

    render(<LockedVersionCard envId="env" />);

    expect(
      screen.queryByRole("button", { name: "Unlock" }),
    ).not.toBeInTheDocument();
  });

  it("lets an admin unlock an earlier locked version the default moved past", async () => {
    state.server = answer({
      lockedVersions: [
        { ...LOCKED_VERSION, suite_version_id: "suite-4", suite_label: "v4" },
      ],
    });

    render(<LockedVersionCard envId="env" />);

    expect(screen.getByText("Ready")).toBeInTheDocument();
    expect(screen.getByText("Earlier locks")).toBeInTheDocument();
    // A locked row adds nothing after its date.
    expect(
      screen.getByText(
        /^Lock 2026\.11\.1 · environment v3, scenarios v4 · [^·]+$/,
      ),
    ).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Unlock" }));
    const dialog = screen.getByRole("dialog");
    expect(
      within(dialog).getByText("Unlock environment v3, scenarios v4?"),
    ).toBeInTheDocument();
    await userEvent.click(
      within(dialog).getByRole("button", { name: "Unlock versions" }),
    );

    expect(calls.unlock).toEqual([{ lockedVersionId: "rel-1" }]);
  });

  it("lists earlier locked versions, unlocked ones included", () => {
    state.server = answer({
      lockedVersions: [
        {
          ...LOCKED_VERSION,
          id: "rel-0",
          label: "2026.11.1",
          suite_version_id: "suite-4",
          suite_label: "v4",
          unlocked_at: "2026-11-26T08:00:00Z",
        },
      ],
    });

    render(<LockedVersionCard envId="env" />);

    expect(
      screen.getByText("Lock environment v3, scenarios v5"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        /^Lock 2026\.11\.1 · environment v3, scenarios v4 · [^·]+ · unlocked$/,
      ),
    ).toBeInTheDocument();
  });

  it("folds earlier locks past the latest three until asked for all", async () => {
    const earlierLocks = (count: number) =>
      Array.from({ length: count }, (_, index) => ({
        ...LOCKED_VERSION,
        id: `rel-${index}`,
        label: `2026.10.${count - index}`,
        suite_version_id: `suite-old-${index}`,
      }));
    state.server = answer({ lockedVersions: earlierLocks(3) });
    const { rerender } = render(<LockedVersionCard envId="env" />);
    expect(screen.getAllByText(/^Lock 2026\.10/)).toHaveLength(3);
    expect(screen.queryByRole("button", { name: /^Show all/ })).toBeNull();

    state.server = answer({ lockedVersions: earlierLocks(5) });
    rerender(<LockedVersionCard envId="env" />);
    expect(screen.getAllByText(/^Lock 2026\.10/)).toHaveLength(3);
    await userEvent.click(
      screen.getByRole("button", { name: "Show all 5 · 2 still locked" }),
    );
    expect(screen.getAllByText(/^Lock 2026\.10/)).toHaveLength(5);
  });

  it("reads the preview from its own read, and the history from the versions read", () => {
    render(<LockedVersionCard envId="env" />);

    expect(asked.versions).toContain("env");
    expect(asked.preview).toContain("env");
    // The versions body has no lock key; the splits come from the preview.
    expect(state.server.versions).not.toHaveProperty("lock");
    expect(
      screen.getByText("Train 54 · Test 14 scenarios once locked."),
    ).toBeInTheDocument();
  });

  it("renders nothing before the server answers", () => {
    state.server = { versions: undefined, preview: undefined };

    const { container } = render(<LockedVersionCard envId="env" />);

    expect(container).toBeEmptyDOMElement();
  });

  it.each([
    ["the preview", { ...answer(), preview: undefined }],
    ["the versions", { ...answer(), versions: undefined }],
  ])("renders nothing while %s is still on its way", (_read, server) => {
    state.server = server;

    const { container } = render(<LockedVersionCard envId="env" />);

    expect(container).toBeEmptyDOMElement();
  });
});

describe("an environment built from a ready one", () => {
  const READY = { id: "ready-1", name: "Retail returns" };

  it("says a lock of the ready scenarios unchanged compares with the ready environment", () => {
    state.server = answer({
      lockedVersions: [
        {
          ...LOCKED_VERSION,
          ready_release: READY,
          comparable_with_ready: true,
        },
      ],
    });

    render(<LockedVersionCard envId="env" />);

    const line = screen.getByTestId("lock-comparison");
    expect(within(line).getByText("Comparable")).toBeInTheDocument();
    expect(line).toHaveTextContent(
      "Same Test scenarios, split and scorer as the ready environment Retail returns",
    );
  });

  it("marks a copy or an edit as not comparable before and after it is locked", () => {
    state.server = answer({
      lock: { ready_release: READY, comparable_with_ready: false },
    });

    const { unmount } = render(<LockedVersionCard envId="env" />);

    expect(
      within(screen.getByTestId("lock-comparison")).getByText("Not comparable"),
    ).toBeInTheDocument();
    unmount();

    state.server = answer({
      lockedVersions: [
        {
          ...LOCKED_VERSION,
          ready_release: READY,
          comparable_with_ready: false,
        },
      ],
    });
    render(<LockedVersionCard envId="env" />);

    expect(screen.getByTestId("lock-comparison")).toHaveTextContent(
      "Scores do not represent the full ready benchmark",
    );
  });

  it("shows no comparison line for an authored environment", () => {
    render(<LockedVersionCard envId="env" />);

    expect(screen.queryByTestId("lock-comparison")).not.toBeInTheDocument();
  });
});

describe("versionLine", () => {
  it("leaves out what an agent without a repository doesn't have", () => {
    expect(
      versionLine({
        agent: { label: "v2", source: { kind: "provider" } },
        environment: { label: "v1" },
        suite: { label: "v3" },
      }),
    ).toBe("agent v2 · environment v1 · scenarios v3");
  });
});

it("shows partial Test coverage without claiming comparable scores, including old inherited locks", () => {
  state.server = answer({
    lockedVersions: [
      {
        ...LOCKED_VERSION,
        train: 45,
        test: 18,
        ready_release: { id: "ready-1", name: "Banking", train: 70, test: 30 },
        comparable_with_ready: true,
      },
    ],
  });
  render(<LockedVersionCard envId="env" />);
  const line = screen.getByTestId("lock-comparison");
  expect(line).toHaveTextContent(
    "This environment: Train 45 · Test 18. Ready environment: Train 70 · Test 30.",
  );
  expect(within(line).getByText("Not comparable")).toBeInTheDocument();
});

describe("LockedVersionCard read errors, pending states, and viewer hint", () => {
  it("shows an error state with Retry when the initial versions or preview read fails without data", async () => {
    state.server = { versions: undefined, preview: undefined };
    state.versionsError = true;
    const user = userEvent.setup();
    render(<LockedVersionCard envId="env-err" />);

    expect(screen.getByTestId("locked-version-error")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(state.refetchVersions).toHaveBeenCalledTimes(1);
  });

  it("keeps a loading state visible instead of vanishing while retrying after a failed initial load", async () => {
    state.server = { versions: undefined, preview: undefined };
    state.versionsError = true;
    const user = userEvent.setup();
    const { rerender } = render(<LockedVersionCard envId="env-retry" />);

    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(state.refetchVersions).toHaveBeenCalledTimes(1);

    state.versionsError = false;
    state.versionsFetching = true;
    rerender(<LockedVersionCard envId="env-retry" />);

    const loading = screen.getByTestId("locked-version-loading");
    expect(loading).toBeInTheDocument();
    expect(within(loading).getByRole("progressbar")).toBeInTheDocument();
  });

  it("keeps cached card data and Unlock action visible with an inline refresh-error notice on background refetch failure", async () => {
    state.server = answer({ lockedVersions: [LOCKED_VERSION] });
    state.versionsError = true;
    const user = userEvent.setup();
    render(<LockedVersionCard envId="env-bg-err" />);

    expect(
      screen.queryByTestId("locked-version-error"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /^unlock$/i }),
    ).toBeInTheDocument();
    const banner = screen.getByTestId("locked-version-refresh-error");
    expect(banner).toHaveTextContent(/could not refresh/i);
    await user.click(within(banner).getByRole("button", { name: "Retry" }));
    expect(state.refetchVersions).toHaveBeenCalledTimes(1);
  });

  it("disables both lock and unlock while either action is pending and shows a spinner", () => {
    state.server = {
      versions: {
        agent: [],
        environment: [piece("env-3", "v3"), piece("env-4", "v4")],
        suite: [piece("suite-5", "v5")],
        locked_versions: [LOCKED_VERSION],
      },
      preview: {
        environment_version_id: "env-4",
        suite_version_id: "suite-5",
        proved: true,
        can_lock: true,
        refusal: null,
        train: 10,
        test: 5,
        test_target: 5,
      },
    };
    state.lockPending = true;
    render(<LockedVersionCard envId="env-pending" />);

    const lockBtn = screen.getByRole("button", { name: /^lock versions$/i });
    const unlockBtn = screen.getByRole("button", { name: /^unlock$/i });
    expect(lockBtn).toBeDisabled();
    expect(unlockBtn).toBeDisabled();
    expect(lockBtn.querySelector('[role="progressbar"]')).not.toBeNull();
  });

  it("renders an inline viewer hint when the user cannot edit", () => {
    state.canEdit = false;
    state.server = {
      versions: {
        agent: [],
        environment: [piece("env-3", "v3")],
        suite: [piece("suite-5", "v5")],
        locked_versions: [],
      },
      preview: {
        environment_version_id: "env-3",
        suite_version_id: "suite-5",
        proved: true,
        can_lock: true,
        refusal: null,
        train: 10,
        test: 5,
        test_target: 5,
      },
    };
    render(<LockedVersionCard envId="env-viewer" />);

    expect(screen.getByTestId("lock-viewer-hint")).toBeInTheDocument();
  });

  it("keeps an absent lock preview as null instead of a blocked preview", () => {
    expect(lockFromApi(null)).toBeNull();
    expect(lockFromApi(undefined)).toBeNull();
    expect(lockFromApi({})).toBeNull();
  });

  it("shows Failed instead of Not proved when the reference check failed", () => {
    state.server = answer({
      lock: {
        proved: false,
        can_lock: false,
        refusal: {
          code: "lock_reference_failed",
          message: "The reference solution failed one or more scenarios.",
        },
      },
    });

    render(<LockedVersionCard envId="env-ref-fail" />);

    expect(screen.getByText("Failed")).toBeInTheDocument();
    expect(screen.queryByText("Not proved")).not.toBeInTheDocument();
  });

  it("renders Lock versions as an outlined secondary action so Run simulation stays primary", () => {
    render(<LockedVersionCard envId="env-ds" />);

    const lockBtn = screen.getByRole("button", { name: "Lock versions" });
    expect(lockBtn.className).toContain("MuiButton-outlined");
    expect(lockBtn.className).not.toContain("MuiButton-containedPrimary");
  });
});
