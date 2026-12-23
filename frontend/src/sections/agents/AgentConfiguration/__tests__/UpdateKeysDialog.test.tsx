import { useState } from "react";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import axios, { endpoints } from "src/utils/axios";
import { render } from "src/utils/test-utils";
import UpdateKeysDialog from "../UpdateKeysDialog";

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal<typeof import("src/utils/axios")>()),
  default: { get: vi.fn(), post: vi.fn() },
}));

const post = vi.mocked(axios.post);
const SAVE_URL = endpoints.agentDefinitions.createVersion("agent-1");

const AGENT = {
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
    inbound: true,
    contact_number: "",
    commit_message: "First version",
  },
};

const access = (canEdit: boolean) => ({
  canCreate: canEdit,
  canEdit,
  canRun: canEdit,
  canUnlockVersion: canEdit,
});

const onClose = vi.fn();
const onComplete = vi.fn();

function Page() {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button onClick={() => setOpen(true)}>Open</button>
      <UpdateKeysDialog
        open={open}
        onClose={() => {
          onClose();
          setOpen(false);
        }}
        onComplete={(response: unknown) => {
          onComplete(response);
          setOpen(false);
        }}
        agentDetails={AGENT}
        agentDefinitionId="agent-1"
      />
    </>
  );
}

const apiKey = () => screen.getByLabelText(/API Key/);
const button = (name: string) => screen.getByRole("button", { name });
const isClosed = () =>
  waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
const backdrop = () =>
  document.querySelector(".MuiDialog-container") as HTMLElement;

async function openDialog() {
  await userEvent.click(button("Open"));
  await screen.findByRole("dialog", { name: "Update Keys for Support agent" });
}

let save: { resolve: (value: unknown) => void; reject: (e: unknown) => void };

async function startSaving() {
  await userEvent.click(button("Save"));
  await waitFor(() =>
    expect(post.mock.calls.map(([url]) => url)).toContain(SAVE_URL),
  );
}

beforeEach(() => {
  onClose.mockReset();
  onComplete.mockReset();
  post.mockReset().mockImplementation((url) =>
    url === SAVE_URL
      ? new Promise((resolve, reject) => {
          save = { resolve, reject };
        })
      : Promise.resolve({ data: {} }),
  );
});

describe("UpdateKeysDialog", () => {
  it.each([
    ["the close button", () => userEvent.click(button("Close"))],
    ["Cancel", () => userEvent.click(button("Cancel"))],
    ["Escape", () => userEvent.keyboard("{Escape}")],
    [
      "a click outside",
      async () => {
        fireEvent.mouseDown(backdrop());
        fireEvent.click(backdrop());
      },
    ],
  ])("closes with %s", async (_way, close) => {
    render(<Page />);
    await openDialog();

    await close();

    await isClosed();
  });

  it("can't be closed while the keys are being saved, then closes once saved", async () => {
    render(<Page />);
    await openDialog();
    await startSaving();

    fireEvent.keyDown(apiKey(), { key: "Escape" });
    fireEvent.mouseDown(backdrop());
    fireEvent.click(backdrop());
    expect(onClose).not.toHaveBeenCalled();
    expect(button("Cancel")).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Close" })).toBeNull();

    const response = { data: { version: { id: "v2" } } };
    save.resolve(response);

    await isClosed();
    expect(onComplete).toHaveBeenCalledExactlyOnceWith(response);
  });

  it("can be closed again after a failed save, and reopens without the old key or error", async () => {
    render(<Page />);
    await openDialog();
    fireEvent.change(apiKey(), { target: { value: "synthetic-new-key" } });
    await startSaving();
    save.reject({ error: "The provider refused this key", statusCode: 400 });
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The provider refused this key",
    );

    await userEvent.click(button("Close"));
    await isClosed();
    await openDialog();

    expect(apiKey()).toHaveValue("synthetic-key");
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("keeps a viewer from saving", async () => {
    vi.mocked(useSimulationAccess).mockReturnValue(access(false));
    try {
      render(<Page />);
      await openDialog();
      expect(button("Save")).toBeDisabled();
    } finally {
      vi.mocked(useSimulationAccess).mockReturnValue(access(true));
    }
  });
});
