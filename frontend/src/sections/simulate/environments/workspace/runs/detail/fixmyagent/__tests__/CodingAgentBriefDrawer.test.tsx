import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SnackbarProvider } from "notistack";

import {
  BLOCKED_BRIEFS,
  HELD_BACK_KEYS,
  SOURCE_RUN_ID,
  fixtureBlockedBrief,
  fixtureBrief,
} from "src/api/simulate-environments/__tests__/fixtures/codingAgent";
import type { BlockedCode } from "src/api/simulate-environments/__tests__/fixtures/codingAgent";
import type { AgentFixCodingAgentBriefApi } from "src/generated/api-contracts/api.schemas";

// The brief route, answered from the fixtures; anything else is a bug.
const api = vi.hoisted(() => ({
  brief: null as AgentFixCodingAgentBriefApi | null,
  briefStatus: 200,
  get: vi.fn<
    (url: string, config?: { params?: unknown }) => Promise<{ data: unknown }>
  >(),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal<typeof import("src/utils/axios")>();
  const routes = actual.endpoints.agentFixRuns;
  api.get.mockImplementation((url, config = {}) => {
    if (url === routes.codingAgentBrief()) {
      expect(config.params).toEqual({ source_run_id: SOURCE_RUN_ID });
      // The app's axios rejects with the body spread plus statusCode.
      if (api.briefStatus === 404) {
        return Promise.reject({ detail: "Not found", statusCode: 404 });
      }
      return Promise.resolve({ data: api.brief });
    }
    return Promise.reject(new Error(`unexpected GET ${url}`));
  });
  return { ...actual, default: { ...actual.default, get: api.get } };
});

const clipboard = vi.hoisted(() => ({
  copy: vi.fn(async (_text: unknown) => true),
}));
vi.mock("src/utils/copyToClipboard", () => ({
  copyToClipboard: clipboard.copy,
}));

const { default: CodingAgentBriefDrawer } = await import(
  "../CodingAgentBriefDrawer"
);
const { attemptsLine } = await import("../codingAgentBrief");
const { codingAgentPrompt } = await import(
  "src/api/simulate-environments/codingAgent"
);

const SETUP_URL = `${window.location.origin}/dashboard/settings/mcp-server`;

function renderDrawer(open = true) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const tree = (isOpen: boolean) => (
    <QueryClientProvider client={client}>
      <SnackbarProvider>
        <CodingAgentBriefDrawer
          open={isOpen}
          onClose={() => {}}
          sourceRunId={SOURCE_RUN_ID}
        />
      </SnackbarProvider>
    </QueryClientProvider>
  );
  const view = render(tree(open));
  return { ...view, setOpen: (isOpen: boolean) => view.rerender(tree(isOpen)) };
}

const briefCalls = () =>
  api.get.mock.calls.filter(([url]) => url.includes("coding-agent-brief"));

beforeEach(() => {
  api.brief = fixtureBrief();
  api.briefStatus = 200;
  api.get.mockClear();
  clipboard.copy.mockClear();
});

describe("Fix with your coding agent: the brief drawer", () => {
  it("reads nothing while closed, and reads the brief afresh on each open", async () => {
    const { setOpen } = renderDrawer(false);
    expect(briefCalls()).toHaveLength(0);
    setOpen(true);
    await screen.findByTestId("coding-agent-brief");
    expect(briefCalls()).toHaveLength(1);
    setOpen(false);
    setOpen(true);
    await waitFor(() => expect(briefCalls()).toHaveLength(2));
  });

  it("shows the brief, then copies exactly what it shows, and says so", async () => {
    const user = userEvent.setup();
    renderDrawer();
    const shown = await screen.findByTestId("coding-agent-brief");
    const prompt = codingAgentPrompt(fixtureBrief(), SETUP_URL);
    expect(shown.textContent).toBe(prompt);
    expect(prompt).toContain("submit_epoch_attempt");
    expect(prompt).toContain("up to 4");
    for (const key of HELD_BACK_KEYS) expect(shown).not.toHaveTextContent(key);

    await user.click(screen.getByRole("button", { name: "Copy brief" }));
    await waitFor(() => expect(clipboard.copy).toHaveBeenCalledTimes(1));
    expect(clipboard.copy.mock.calls[0][0]).toBe(shown.textContent);
    expect(
      await screen.findByText("Copied. Paste it into your coding agent."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Copied" })).toBeInTheDocument();
    // Copying reads nothing more: what was shown is what went out.
    expect(briefCalls()).toHaveLength(1);
  });

  it("says who pays for checking the attempts, and how many the run has left", async () => {
    renderDrawer();
    await screen.findByTestId("coding-agent-brief");
    expect(
      screen.getByText(
        "Future AGI checks each attempt your coding agent sends as an Epoch on this run, and charges it to this workspace's credits. A run takes at most 4 attempts; this one has 3 left.",
      ),
    ).toBeInTheDocument();
  });

  it("keeps Copy brief off until the brief has arrived", () => {
    api.get.mockImplementationOnce(() => new Promise(() => {}));
    renderDrawer();
    expect(screen.getByRole("button", { name: "Copy brief" })).toBeDisabled();
    expect(
      screen.getByText(attemptsLine(undefined), { exact: true }),
    ).toBeInTheDocument();
  });

  it.each(Object.keys(BLOCKED_BRIEFS) as BlockedCode[])(
    "shows why a brief blocked by %s can't be used, in the platform's words, and copies nothing",
    async (code) => {
      api.brief = fixtureBlockedBrief(code);
      const user = userEvent.setup();
      renderDrawer();
      expect(await screen.findByText(BLOCKED_BRIEFS[code])).toBeInTheDocument();
      expect(screen.queryByTestId("coding-agent-brief")).toBeNull();
      expect(document.body).not.toHaveTextContent(code);
      const copy = screen.getByRole("button", { name: "Copy brief" });
      expect(copy).toBeDisabled();
      await user.click(copy).catch(() => {});
      expect(clipboard.copy).not.toHaveBeenCalled();
    },
  );

  it("says the run may have been deleted when there is no brief, and copies nothing", async () => {
    api.briefStatus = 404;
    renderDrawer();
    expect(
      await screen.findByText(
        "Future AGI has no brief for this run. The run may have been deleted. Reload the page and try again.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Copy brief" })).toBeDisabled();
    expect(clipboard.copy).not.toHaveBeenCalled();
  });
});
