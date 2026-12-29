import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import { topicWaits } from "../../workspace/__tests__/topicWaits";
import { readReturnToTopic } from "../../workspace/returnToTopic";
import {
  act,
  render as baseRender,
  fireEvent,
  screen,
  waitFor,
} from "src/utils/test-utils";

const uploadDocument = vi.hoisted(() => vi.fn());
const nextKey = vi.hoisted(() => vi.fn());
vi.mock("src/api/simulate-environments/designDocuments", () => ({
  useUploadDesignDocument: () => uploadDocument,
}));
vi.mock("../../workspace/sources/KnowledgeBasePicker", () => ({
  default: ({ onPick }) => (
    <button
      onClick={() =>
        onPick({
          kb: { id: "kb-1", name: "Policies" },
          files: [{ id: "file-1" }],
        })
      }
    >
      Pick policies
    </button>
  ),
}));

const navigate = vi.fn();
vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return { ...actual, useNavigate: () => navigate };
});

vi.mock("src/api/agents/connectedAgents", () => ({
  useConnectedAgents: () => ({
    data: {
      items: [
        { id: "a1", name: "ShopMate", modality: "text", source: "retell" },
      ],
      total: 1,
    },
    isLoading: false,
  }),
}));

vi.mock("src/api/agent-definition/agent-definition-version", () => ({
  useAgentDefinitionVersions: ({ selectedAgentId }) => ({
    data: selectedAgentId
      ? { pages: [{ results: [{ id: "version-1", is_active: true }] }] }
      : undefined,
    isLoading: false,
  }),
}));

vi.mock("src/api/harness/releases", () => ({
  useHarnessReleaseFit: vi.fn(() => ({ data: null, isError: false })),
  createHarnessAdaptation: vi.fn(),
  createHarnessCustomization: vi.fn(),
}));

vi.mock("src/api/harness/harness", () => ({
  harnessIdempotencyKey: () => nextKey(),
}));

const { createHarnessCustomization } = await import("src/api/harness/releases");
const { default: ReadyEnvironmentPanel } = await import(
  "../starts/ReadyEnvironmentPanel"
);
const { readyEnvironmentFrom } = await import("../readyEnvironments");

const RELEASE = {
  id: "rel-1",
  digest: "sha256:" + "ab".repeat(32),
  name: "retail",
  system: true,
  parent: null,
  tools: [{ name: "get_order", description: "", mutates_state: false }],
  policy: { parameters: [], agent_rules: [] },
  suites: [
    {
      id: "suite-1",
      digest: "sha256:" + "cd".repeat(32),
      name: "retail_base",
      scenario_count: 3,
    },
  ],
  catalogue: {
    title: "Retail",
    summary: "An online clothing store.",
    channel: "chat",
    records: { orders: 38 },
    apps: [],
    example_requests: [],
  },
  derived_from: null,
};
const world = readyEnvironmentFrom(RELEASE);

const render = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return baseRender(
    <QueryClientProvider client={client}>
      <ReadyEnvironmentPanel item={{ world, initialTab: "customize" }} />
    </QueryClientProvider>,
  );
};
const build = () => screen.getByRole("button", { name: "Build my copy" });
const change = () =>
  screen.getByRole("textbox", { name: "What should change" });

beforeEach(() => {
  nextKey.mockReset().mockReturnValue("idem-copy");
  uploadDocument.mockReset();
  uploadDocument.mockResolvedValue({ id: "doc-1" });
  navigate.mockReset();
  createHarnessCustomization.mockReset();
  createHarnessCustomization.mockResolvedValue({ job: { job_id: "copy-job" } });
  vi.mocked(useSimulationAccess).mockReturnValue({
    canEdit: true,
    canRun: true,
  });
});

describe("Customize a private copy", () => {
  it("needs only a change before it builds, no agent", () => {
    render();

    // The copy is the organization's: no agent is asked for.
    expect(screen.queryByRole("radio", { name: "ShopMate" })).toBeNull();
    expect(build()).toBeDisabled();
    expect(
      screen.getByText("Describe a change or attach your policies."),
    ).toBeInTheDocument();
    fireEvent.change(change(), { target: { value: "   " } });
    expect(build()).toBeDisabled();
    fireEvent.change(change(), { target: { value: "Add a loyalty tier" } });
    expect(build()).toBeEnabled();
  });

  it("keeps the typed change when you leave the tab and come back", () => {
    render();
    fireEvent.change(change(), { target: { value: "Add a loyalty tier" } });
    fireEvent.click(screen.getByRole("tab", { name: "World" }));
    fireEvent.click(screen.getByRole("tab", { name: "Customize" }));
    expect(change()).toHaveValue("Add a loyalty tier");
  });

  it("starts the copy with the change and opens its design", async () => {
    render();
    fireEvent.change(change(), {
      target: { value: "  Refunds over $500 need a supervisor " },
    });

    topicWaits();
    fireEvent.click(build());

    await waitFor(() =>
      expect(navigate).toHaveBeenCalledWith(
        "/dashboard/simulate/environments/copy-job",
      ),
    );
    expect(readReturnToTopic()?.environmentId).toBe("copy-job");
    expect(createHarnessCustomization).toHaveBeenCalledWith({
      suite_id: "suite-1",
      name: "Retail copy",
      change: "Refunds over $500 need a supervisor",
      idempotency_key: "idem-copy",
    });
  });

  it("does not pull someone who already left to the new copy", async () => {
    let resolve;
    createHarnessCustomization.mockReturnValue(
      new Promise((done) => {
        resolve = done;
      }),
    );
    const { unmount } = render();
    fireEvent.change(change(), { target: { value: "Add a loyalty tier" } });
    fireEvent.click(build());
    await waitFor(() => expect(createHarnessCustomization).toHaveBeenCalled());
    unmount();
    await act(async () => resolve({ job: { job_id: "copy-job" } }));
    await act(() => new Promise((done) => setTimeout(done, 20)));
    expect(navigate).not.toHaveBeenCalled();
  });

  it("reuses a failed request key until the change is edited", async () => {
    nextKey.mockReturnValueOnce("first").mockReturnValueOnce("second");
    createHarnessCustomization.mockRejectedValue({
      message: "Temporarily unavailable",
    });
    render();
    fireEvent.change(change(), { target: { value: "Add a loyalty tier" } });
    fireEvent.click(build());
    await waitFor(() => expect(build()).toBeEnabled());
    fireEvent.click(build());
    await waitFor(() =>
      expect(createHarnessCustomization).toHaveBeenCalledTimes(2),
    );
    await waitFor(() => expect(build()).toBeEnabled());
    fireEvent.change(change(), {
      target: { value: "Change the refund limit" },
    });
    fireEvent.click(build());
    await waitFor(() =>
      expect(createHarnessCustomization).toHaveBeenCalledTimes(3),
    );
    expect(
      createHarnessCustomization.mock.calls.map(
        ([body]) => body.idempotency_key,
      ),
    ).toEqual(["first", "first", "second"]);
  });

  it("takes a new request key when the first was used for another request", async () => {
    nextKey.mockReturnValueOnce("first").mockReturnValueOnce("second");
    createHarnessCustomization.mockRejectedValueOnce({
      error: "idempotency_conflict",
      message: "This key was used for another request.",
    });
    render();
    fireEvent.change(change(), { target: { value: "Add a loyalty tier" } });
    fireEvent.click(build());
    await waitFor(() => expect(build()).toBeEnabled());
    fireEvent.click(build());
    await waitFor(() => expect(navigate).toHaveBeenCalled());
    expect(
      createHarnessCustomization.mock.calls.map(
        ([body]) => body.idempotency_key,
      ),
    ).toEqual(["first", "second"]);
  });

  it("says why a copy wasn't started and keeps the change", async () => {
    createHarnessCustomization.mockRejectedValue({
      error: "customization_unsupported",
      message:
        "only a ready environment that extends no other can be customized",
    });
    render();
    fireEvent.change(change(), { target: { value: "Add a loyalty tier" } });

    fireEvent.click(build());

    expect(
      await screen.findByText(/extends no other can be customized/),
    ).toBeInTheDocument();
    expect(change()).toHaveValue("Add a loyalty tier");
    expect(navigate).not.toHaveBeenCalled();
    expect(build()).toBeEnabled();
  });

  it("uploads a policy and permits sources without typed changes", async () => {
    render();
    fireEvent.change(screen.getByTestId("build-files"), {
      target: {
        files: [
          new File(["policy"], "refunds.pdf", { type: "application/pdf" }),
        ],
      },
    });
    await waitFor(() => expect(build()).toBeEnabled());
    fireEvent.click(
      screen.getByRole("checkbox", { name: "Use refunds.pdf as policy" }),
    );
    fireEvent.click(build());
    await waitFor(() =>
      expect(createHarnessCustomization).toHaveBeenCalledWith(
        expect.objectContaining({
          change: "",
          source_selection: {
            document_ids: ["doc-1"],
            document_purposes: { "doc-1": "policy" },
            knowledge_base: [],
          },
        }),
      ),
    );
  });

  it("sends knowledge-base selections together with typed changes", async () => {
    render();
    fireEvent.click(
      screen.getByRole("button", { name: "Select Knowledge Base" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Pick policies" }));
    fireEvent.change(change(), {
      target: { value: "Keep the existing fraud rules" },
    });
    fireEvent.click(build());
    await waitFor(() =>
      expect(createHarnessCustomization).toHaveBeenCalledWith(
        expect.objectContaining({
          change: "Keep the existing fraud rules",
          source_selection: {
            document_ids: [],
            document_purposes: {},
            knowledge_base: [
              { kind: "knowledge_base", kb_id: "kb-1", file_ids: ["file-1"] },
            ],
          },
        }),
      ),
    );
  });

  it("does not start with an unfinished or failed upload", async () => {
    let refuse;
    uploadDocument.mockImplementation(
      () =>
        new Promise((_, reject) => {
          refuse = reject;
        }),
    );
    render();
    fireEvent.change(change(), { target: { value: "Update refunds" } });
    fireEvent.change(screen.getByTestId("build-files"), {
      target: {
        files: [
          new File(["policy"], "refunds.pdf", { type: "application/pdf" }),
        ],
      },
    });
    expect(build()).toBeDisabled();
    refuse({ code: "upload_failed" });
    await screen.findByRole("button", { name: /Retry/i });
    expect(build()).toBeDisabled();
    expect(createHarnessCustomization).not.toHaveBeenCalled();
  });

  it("a viewer can't build a copy", () => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canEdit: false,
      canRun: false,
    });
    render();
    fireEvent.change(change(), { target: { value: "Add a loyalty tier" } });

    expect(build()).toBeDisabled();
  });
});

describe("a private copy in the ready environments", () => {
  it("reads as the world it was made from, and is private", () => {
    const copy = readyEnvironmentFrom({
      ...RELEASE,
      id: "rel-2",
      name: "retail_copy_ab12cd",
      system: false,
      catalogue: null,
      derived_from: {
        digest: RELEASE.digest,
        name: "retail",
        title: "Retail",
      },
    });

    expect(copy.name).toBe("Retail · copy");
    expect(copy.copyOf).toBe("Retail");
    expect(copy.system).toBe(false);
    // Sealed without catalogue metadata: its rows aren't counted, so none are claimed.
    expect(copy.recordCount).toBeNull();
    expect(readyEnvironmentFrom(RELEASE).recordCount).toBeGreaterThan(0);
  });
});
