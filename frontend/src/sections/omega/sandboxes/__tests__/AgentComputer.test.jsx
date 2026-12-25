import React from "react";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { CAPS_V2, fakeApi, renderSandboxes, sandboxView } from "./helpers";
import { session, workspace } from "./session-mock";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/sections/omega/shared", async (importOriginal) => ({
  ...(await importOriginal()),
  useOmegaSession: () => session,
}));

const { default: SandboxesListPage } = await import("../SandboxesListPage");
const { default: DetailActions } = await import("../detail/DetailActions");

const computer = sandboxView({
  id: "sbx_agent000000000000000000",
  name: "agent-computer-cmp_792b6a8f4aed4ea83e73e87c",
});
const own = sandboxView();

beforeEach(() => {
  Object.assign(session, { state: "ready", code: null, message: null });
});

describe("The computer of an agent", () => {
  it("is marked in the list, and a sandbox of a person is not", async () => {
    renderSandboxes(<SandboxesListPage />, {
      api: fakeApi({
        list: vi.fn(async () => ({
          sandboxes: [computer, own],
          caps: CAPS_V2,
        })),
      }),
    });
    const name = await screen.findByText(computer.name);
    expect(
      within(name.parentElement).getByText("Agent's computer"),
    ).toBeVisible();
    expect(screen.getAllByText("Agent's computer")).toHaveLength(1);
  });

  it("is hibernated only after a question that names the agent", async () => {
    const hibernate = vi.fn(async () => ({}));
    renderSandboxes(<DetailActions sandbox={computer} />, {
      api: fakeApi({ hibernate }),
    });
    fireEvent.click(await screen.findByTestId("sandbox-hibernate"));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("A command that it runs now is cut off.");
    expect(hibernate).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole("button", { name: "Hibernate" }));
    await waitFor(() => expect(hibernate).toHaveBeenCalledTimes(1));
  });

  it("is named in the question before it is deleted", async () => {
    const { unmount } = renderSandboxes(<DetailActions sandbox={computer} />);
    fireEvent.click(await screen.findByTestId("sandbox-delete"));
    expect(screen.getByTestId("sandbox-delete-agent")).toHaveTextContent(
      "An agent works in this computer, yours or a colleague's.",
    );
    unmount();
    renderSandboxes(<DetailActions sandbox={own} />);
    fireEvent.click(await screen.findByTestId("sandbox-delete"));
    expect(screen.queryByTestId("sandbox-delete-agent")).toBeNull();
  });

  it("asks nothing for a sandbox of one's own", async () => {
    const hibernate = vi.fn(async () => ({}));
    renderSandboxes(<DetailActions sandbox={own} />, {
      api: fakeApi({ hibernate }),
    });
    fireEvent.click(await screen.findByTestId("sandbox-hibernate"));
    await waitFor(() => expect(hibernate).toHaveBeenCalledTimes(1));
    expect(screen.queryByRole("dialog")).toBeNull();
  });
});
