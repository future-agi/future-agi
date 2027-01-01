import { fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import axios, { endpoints } from "src/utils/axios";
import { render } from "src/utils/test-utils";
import AddNewVersionDrawer from "../AddNewVersionDrawer";

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal<typeof import("src/utils/axios")>()),
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ orgLimit: {} }),
}));
vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal<typeof import("react-router")>()),
  useParams: () => ({ agentDefinitionId: "agent-1" }),
}));
vi.mock("src/api/knowledge-base/files", () => ({
  useKnowledgeBaseList: () => ({ data: [] }),
}));

const urls = endpoints.agentDefinitions;
const post = vi.mocked(axios.post);

const VAPI_VERSION = {
  id: "v1",
  agent_kind: "hosted",
  api_key: "synthetic-key",
  configuration_snapshot: {
    agent_name: "Support agent",
    agent_type: "voice",
    provider: "vapi",
    assistant_id: "asst_1",
    authentication_method: "api_key",
    languages: ["en"],
    description: "Answers support questions",
    inbound: false,
    contact_number: "",
    commit_message: "",
  },
};

const access = (canEdit: boolean) => ({
  canCreate: canEdit,
  canEdit,
  canRun: canEdit,
  canUnlockVersion: canEdit,
});

const commitMessage = () =>
  screen.getByLabelText(/What's changing in this version/);
const createButton = () =>
  screen.getByRole("button", { name: "Create version v2" });
const postsTo = (url: string) =>
  post.mock.calls.filter(([called]) => called === url);

async function openDrawer() {
  const onClose = vi.fn();
  const onVersionChange = vi.fn();
  render(
    <AddNewVersionDrawer
      open
      onClose={onClose}
      latestVersion={1}
      versionId="v1"
      onVersionChange={onVersionChange}
    />,
  );
  await screen.findByDisplayValue("Answers support questions");
  return { onClose, onVersionChange };
}

beforeEach(() => {
  post.mockReset().mockResolvedValue({ data: {} });
  vi.mocked(axios.get)
    .mockReset()
    .mockImplementation(async (url) => ({
      data: url === urls.versionDetail("agent-1", "v1") ? VAPI_VERSION : {},
    }));
});

describe("AddNewVersionDrawer", () => {
  it("says what is missing when an unfinished version is submitted", async () => {
    await openDrawer();
    fireEvent.change(screen.getByDisplayValue("Answers support questions"), {
      target: { value: "" },
    });

    await userEvent.click(createButton());

    expect(
      await screen.findByText("Commit message is required"),
    ).toBeInTheDocument();
    expect(screen.getByText("Description is required")).toBeInTheDocument();
    expect(createButton()).toBeEnabled();
    expect(postsTo(urls.createVersion("agent-1"))).toEqual([]);
  });

  it("asks the provider about the key when saving, not while typing", async () => {
    await openDrawer();
    await userEvent.type(commitMessage(), "Change");
    expect(postsTo(urls.verifyApiKey)).toEqual([]);

    await userEvent.click(createButton());

    await waitFor(() =>
      expect(postsTo(urls.createVersion("agent-1"))).toHaveLength(1),
    );
    expect(postsTo(urls.verifyApiKey)).toHaveLength(1);
  });

  it("stays open until the save ends, then opens the saved version", async () => {
    let finish: (response: unknown) => void = () => {};
    post.mockImplementation((url) =>
      url === urls.createVersion("agent-1")
        ? new Promise((resolve) => {
            finish = resolve;
          })
        : Promise.resolve({ data: {} }),
    );
    const { onClose, onVersionChange } = await openDrawer();
    await userEvent.type(commitMessage(), "Change");
    await userEvent.click(createButton());
    await waitFor(() =>
      expect(postsTo(urls.createVersion("agent-1"))).toHaveLength(1),
    );

    expect(screen.getByRole("button", { name: "Close" })).toBeDisabled();
    fireEvent.keyDown(commitMessage(), { key: "Escape" });
    expect(screen.queryByText("Discard changes?")).toBeNull();
    expect(onClose).not.toHaveBeenCalled();

    finish({ data: { version: { id: "v2" } } });

    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(onVersionChange).toHaveBeenCalledWith("v2");
  });

  it("keeps a viewer from creating a version", async () => {
    vi.mocked(useSimulationAccess).mockReturnValue(access(false));
    try {
      await openDrawer();
      expect(createButton()).toBeDisabled();
    } finally {
      vi.mocked(useSimulationAccess).mockReturnValue(access(true));
    }
  });
});
