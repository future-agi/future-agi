import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  render as baseRender,
  fireEvent,
  screen,
  waitFor,
} from "src/utils/test-utils";
import * as epoch from "src/hooks/useEpochSocket";

/* Which version of the agent Use with my agent adapts. */

vi.mock("src/api/agents/connectedAgents", () => ({
  useConnectedAgents: () => ({
    data: {
      items: [
        {
          id: "a1",
          name: "ShopMate",
          modality: "text",
          source: "retell",
          observeProject: { id: "p-1", name: "shopmate" },
        },
      ],
      total: 1,
    },
    isLoading: false,
  }),
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { get: vi.fn(), post: vi.fn() } };
});

const useHarnessReleaseFit = vi.fn(() => ({ data: undefined }));
vi.mock("src/api/harness/releases", () => ({
  useHarnessReleaseFit: (choice) => useHarnessReleaseFit(choice),
  createHarnessAdaptation: vi.fn(),
}));

vi.mock("src/api/simulate-environments/rlAccess", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    getReadyRlAccess: vi.fn().mockRejectedValue({ statusCode: 404 }),
  };
});

const { default: axios } = await import("src/utils/axios");
const { default: ReadyEnvironmentPanel } = await import(
  "../starts/ReadyEnvironmentPanel"
);
const { readyEnvironmentFrom } = await import("../readyEnvironments");

const world = readyEnvironmentFrom({
  id: "rel-1",
  digest: "sha256:" + "ab".repeat(32),
  name: "retail",
  system: true,
  tools: [],
  policy: { parameters: [], agent_rules: [] },
  suites: [{ id: "suite-1", name: "retail_base", scenario_count: 2 }],
  catalogue: null,
});

const version = (n, extra = {}) => ({
  id: `version-${n}`,
  version_name_display: `v${n}`,
  is_active: false,
  ...extra,
});
// 25 versions, newest first, ten to a page.
const pagesOf = (active, broken = null) => {
  const all = Array.from({ length: 25 }, (_, i) =>
    version(25 - i, { is_active: 25 - i === active }),
  );
  axios.get.mockImplementation((url, { params: { page } }) =>
    page === broken
      ? Promise.reject({ message: "versions are down" })
      : Promise.resolve({
          data: {
            results: all.slice((page - 1) * 10, page * 10),
            current_page: page,
            next: page < 3 ? `?page=${page + 1}` : null,
          },
        }),
  );
};

const render = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  client.setQueryData(["agents", "connect", "availability"], {
    reading_enabled: true,
  });
  baseRender(
    <QueryClientProvider client={client}>
      <ReadyEnvironmentPanel item={{ world, initialTab: "start" }} />
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByRole("radio", { name: "ShopMate" }));
};
const fitVersions = () => [
  ...new Set(
    useHarnessReleaseFit.mock.calls
      .map(([choice]) => choice.agentVersionId)
      .filter(Boolean),
  ),
];

beforeEach(() => {
  axios.get.mockReset();
  useHarnessReleaseFit.mockClear();
});

describe("the version adapted", () => {
  it("is the active one, however many versions came after it, and is shown", async () => {
    pagesOf(3);
    render();

    expect(await screen.findByText("v3")).toBeInTheDocument();
    expect(screen.getByText("Agent version")).toBeInTheDocument();
    expect(fitVersions()).toEqual(["version-3"]);
  });

  it("reads no more pages than it needs", async () => {
    pagesOf(24);
    render();

    expect(await screen.findByText("v24")).toBeInTheDocument();
    expect(axios.get).toHaveBeenCalledTimes(1);
  });

  it("is the latest when none is active", async () => {
    pagesOf(null);
    render();

    expect(await screen.findByText("v25")).toBeInTheDocument();
    expect(axios.get).toHaveBeenCalledTimes(3);
  });

  it("isn't guessed when its page can't be read, and is found on a retry", async () => {
    pagesOf(13, 2);
    render();

    expect(
      await screen.findByText(
        "Couldn't read the agent's versions: versions are down",
      ),
    ).toBeInTheDocument();
    expect(fitVersions()).toEqual([]);

    pagesOf(13);
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));

    await waitFor(() => expect(fitVersions()).toEqual(["version-13"]));
  });
});

const onlyVersion = (...states) => {
  let call = 0;
  axios.get.mockImplementation(() => {
    const state = states[Math.min(call, states.length - 1)];
    call += 1;
    return Promise.resolve({
      data: {
        results: [version(1, { is_active: true, ...state })],
        current_page: 1,
        next: null,
      },
    });
  });
};
const actions = () => [
  screen.getByRole("button", { name: "Adapt to my agent" }),
  screen.getByRole("button", { name: "Run the same cases" }),
];

describe("a version that hasn't passed its check", () => {
  it("is not adapted while it is still being read, and says so", async () => {
    onlyVersion({ preflight_status: "pending", check_step: "reading" });
    render();

    expect(
      await screen.findByText(
        "v1 is still being read. This updates on its own.",
      ),
    ).toBeInTheDocument();
    expect(fitVersions()).toEqual([]);
    actions().forEach((button) => expect(button).toBeDisabled());
  });

  it("says it is still being checked once the read is done", async () => {
    onlyVersion({ preflight_status: "pending", check_step: "check" });
    render();

    expect(
      await screen.findByText(
        "v1 is still being checked. This updates on its own.",
      ),
    ).toBeInTheDocument();
    expect(fitVersions()).toEqual([]);
  });

  it("says why it failed and is never adapted", async () => {
    onlyVersion({
      preflight_status: "failed",
      check_failure: { code: "credentials_rejected", message: "Key rejected." },
    });
    render();

    expect(
      await screen.findByText(
        "v1 failed its check: Key rejected. Fix it on the Agents page to use it here.",
      ),
    ).toBeInTheDocument();
    expect(fitVersions()).toEqual([]);
    actions().forEach((button) => expect(button).toBeDisabled());
  });

  // The update sent when that reading ends names the other environment, not this
  // agent, so a connected live socket changes nothing here.
  it.each([
    ["down", false],
    ["connected", true],
  ])(
    "is not adapted while another environment is still reading it, with the live socket %s",
    async (_, connected) => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      const socket = vi
        .spyOn(epoch, "useEpochSocket")
        .mockReturnValue({ connected, workspaceConnected: connected });
      try {
        onlyVersion(
          {
            preflight_status: "passed",
            check_step: null,
            reading_environment: { id: "env-1", name: "Checkout read" },
          },
          {
            preflight_status: "passed",
            check_step: null,
            reading_environment: null,
          },
        );
        render();
        const text =
          'v1 is still being read for the environment "Checkout read". This updates on its own.';
        expect(await screen.findByText(text)).toBeInTheDocument();
        expect(fitVersions()).toEqual([]);
        actions().forEach((button) => expect(button).toBeDisabled());

        await vi.advanceTimersByTimeAsync(5000);

        await waitFor(() => expect(fitVersions()).toEqual(["version-1"]));
        expect(screen.queryByText(text)).not.toBeInTheDocument();
      } finally {
        socket.mockRestore();
        vi.useRealTimers();
      }
    },
  );

  it("is not adapted while an environment outside the workspace is still reading it", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      onlyVersion(
        {
          preflight_status: "passed",
          check_step: null,
          reading_environment: { id: null, name: null },
        },
        {
          preflight_status: "passed",
          check_step: null,
          reading_environment: null,
        },
      );
      render();
      const text =
        "v1 is still being read for another environment in your organization. This updates on its own.";
      expect(await screen.findByText(text)).toBeInTheDocument();
      expect(fitVersions()).toEqual([]);
      actions().forEach((button) => expect(button).toBeDisabled());

      await vi.advanceTimersByTimeAsync(5000);

      await waitFor(() => expect(fitVersions()).toEqual(["version-1"]));
      expect(screen.queryByText(text)).not.toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("is fitted on its own once its read passes", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      onlyVersion(
        { preflight_status: "pending", check_step: "reading" },
        { preflight_status: "passed", check_step: null },
      );
      render();
      expect(
        await screen.findByText(
          "v1 is still being read. This updates on its own.",
        ),
      ).toBeInTheDocument();

      await vi.advanceTimersByTimeAsync(5000);

      await waitFor(() => expect(fitVersions()).toEqual(["version-1"]));
      expect(
        screen.queryByText("v1 is still being read. This updates on its own."),
      ).not.toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });
});
