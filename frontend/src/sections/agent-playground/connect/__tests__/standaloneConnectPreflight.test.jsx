import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { preflightHarnessJob } from "src/api/harness/harness";
import axios, { endpoints } from "src/utils/axios";
import {
  fireEvent,
  renderWithRouter,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import GitHubConnectFlow from "../GitHubConnectFlow";
import UploadConnectFlow from "../UploadConnectFlow";

vi.mock("src/api/harness/harness", async (original) => ({
  ...(await original()),
  preflightHarnessJob: vi.fn(),
}));

vi.mock("src/auth/hooks", async (original) => ({
  ...(await original()),
  useAuthContext: () => ({ role: "Member" }),
}));

const repository = "example/agents";
const sha = "a".repeat(40);

afterEach(() => {
  sessionStorage.clear();
  vi.restoreAllMocks();
});

it.each([
  {
    kind: "upload",
    Flow: UploadConnectFlow,
    draft: { folder: { name: "agents", sourceId: "archive-1", files: 2 } },
    source: { kind: "archive", archive_artifact_id: "archive-1" },
  },
  {
    kind: "github",
    Flow: GitHubConnectFlow,
    draft: { mode: "link", link: repository },
    source: { kind: "github", repository, commit_sha: sha },
  },
])(
  "preflights a multi-agent $kind source and returns the persisted entry to an embedded caller",
  async ({ kind, Flow, draft, source }) => {
    const onConnected = vi.fn();
    const draftKey = `ready.connect.release.${kind}`;
    sessionStorage.setItem(
      `agents.connect.${kind}.draft`,
      JSON.stringify({ name: "Separate Agents draft" }),
    );
    sessionStorage.setItem(draftKey, JSON.stringify(draft));
    const api = endpoints.agentDefinitions;
    vi.spyOn(axios, "get").mockImplementation(async (url) => {
      if (url === endpoints.integrations.connections.list)
        return { data: { result: { connections: [] } } };
      if (url === api.scanDetail("scan-1"))
        return {
          data: {
            id: "scan-1",
            status: "found",
            commit_sha: sha,
            agents: ["support", "billing"].map((name) => ({
              name,
              entry: `${name}.py`,
            })),
          },
        };
      throw new Error(`Unexpected GET ${url}`);
    });
    const post = vi.spyOn(axios, "post").mockImplementation(async (url) => {
      if (url === api.scan) return { data: { id: "scan-1" } };
      if (url === api.connect) return { data: { agent_id: "billing-1" } };
      throw new Error(`Unexpected POST ${url}`);
    });
    vi.mocked(preflightHarnessJob)
      .mockReset()
      .mockResolvedValue({ ready_to_submit: true });
    renderWithRouter(
      <QueryClientProvider client={new QueryClient()}>
        <Flow draftKey={draftKey} onConnected={onConnected} />
      </QueryClientProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: "Find agents" }));
    const billing = await screen.findByTestId("found-agent-billing");
    fireEvent.click(within(billing).getByRole("radio"));
    fireEvent.click(screen.getByRole("button", { name: /^Next/ }));
    fireEvent.change(screen.getByPlaceholderText("Support agent"), {
      target: { value: "Billing team" },
    });
    const connect = screen.getByRole("button", { name: /^Connect agent/ });
    expect(connect).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Run preflight" }));
    await waitFor(() => expect(connect).toBeEnabled());
    expect(preflightHarnessJob).toHaveBeenCalledWith(
      expect.objectContaining({
        source: expect.objectContaining(source),
      }),
    );
    expect(onConnected).not.toHaveBeenCalled();
    fireEvent.click(connect);
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith(
        api.connect,
        expect.objectContaining({
          ...source,
          entry: "billing.py",
          name: "Billing team",
        }),
      ),
    );
    await waitFor(() =>
      expect(onConnected).toHaveBeenCalledWith(
        expect.objectContaining({
          id: "billing-1",
          name: "Billing team",
          modality: "text",
          source: source.kind,
        }),
      ),
    );
    expect(window.location.pathname).toBe("/");
    expect(sessionStorage.getItem(draftKey)).toBeNull();
    expect(
      JSON.parse(sessionStorage.getItem(`agents.connect.${kind}.draft`)),
    ).toEqual({ name: "Separate Agents draft" });
  },
);
