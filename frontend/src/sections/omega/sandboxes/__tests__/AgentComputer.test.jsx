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
const { default: SandboxDetailPage } = await import("../SandboxDetailPage");
const { default: DetailActions } = await import("../detail/DetailActions");
const { default: SnapshotsTab } = await import("../detail/SnapshotsTab");

const computer = sandboxView({
  id: "sbx_agent000000000000000000",
  name: "agent-computer-cmp_792b6a8f4aed4ea83e73e87c",
});
/** The same where the server names the chat, as it does for who can open it. */
const working = {
  ...computer,
  id: "sbx_agent000000000000000001",
  usedBy: [
    {
      runId: "conv_42",
      taskId: "task_1",
      agentId: "agent_7",
      title: "Check 24 orders",
    },
  ],
};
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

  it("offers no snapshot while it runs, which the server refuses", async () => {
    const { unmount } = renderSandboxes(
      <>
        <DetailActions sandbox={computer} />
        <SnapshotsTab sandbox={computer} />
      </>,
    );
    await screen.findByTestId("sandbox-hibernate");
    expect(screen.queryByTestId("sandbox-quick-snapshot")).toBeNull();
    expect(screen.getByTestId("snapshot-take")).toBeDisabled();
    expect(
      screen.getByLabelText(
        "The computer of an agent can't be saved as a snapshot while it runs",
      ),
    ).toBeInTheDocument();
    unmount();
    renderSandboxes(
      <>
        <DetailActions sandbox={own} />
        <SnapshotsTab sandbox={own} />
      </>,
    );
    expect(await screen.findByTestId("sandbox-quick-snapshot")).toBeEnabled();
    expect(screen.getByTestId("snapshot-take")).toBeEnabled();
  });

  it("says in the list and beside its name for which chat it works", async () => {
    const { unmount } = renderSandboxes(<SandboxesListPage />, {
      api: fakeApi({
        list: vi.fn(async () => ({
          sandboxes: [working, computer, own],
          caps: CAPS_V2,
        })),
      }),
    });
    const rows = await screen.findAllByTestId("sandbox-row-chat");
    expect(rows.map((row) => row.textContent)).toEqual([
      "Works for the chat Check 24 orders",
    ]);
    unmount();
    renderSandboxes(<SandboxDetailPage />, {
      api: fakeApi({ get: vi.fn(async () => working) }),
      route: `/dashboard/sandboxes/${working.id}`,
    });
    const link = await screen.findByTestId("sandbox-chat");
    expect(link).toHaveTextContent("Check 24 orders");
    expect(link).toHaveAttribute("href", "/dashboard/console/chat/conv_42");
    // Said once, not again far below on the page.
    expect(screen.queryByTestId("overview-used-by")).toBeNull();
  });

  it("shows no count of commands, which the server does not keep for an agent", async () => {
    const { unmount } = renderSandboxes(<SandboxDetailPage />, {
      api: fakeApi({ get: vi.fn(async () => working) }),
      route: `/dashboard/sandboxes/${working.id}`,
    });
    await screen.findByTestId("overview-hibernates");
    expect(screen.queryByText("Commands run")).toBeNull();
    expect(screen.queryByText("Last command")).toBeNull();
    unmount();
    const { unmount: gone } = renderSandboxes(<SandboxDetailPage />, {
      api: fakeApi({
        get: vi.fn(async () => ({ ...computer, state: "destroyed" })),
      }),
      route: `/dashboard/sandboxes/${computer.id}`,
    });
    await screen.findByTestId("overview-deleted-at");
    expect(screen.queryByText("Commands run")).toBeNull();
    gone();
    renderSandboxes(<SandboxDetailPage />, {
      api: fakeApi({ get: vi.fn(async () => own) }),
      route: `/dashboard/sandboxes/${own.id}`,
    });
    expect(await screen.findByTestId("overview-exec-count")).toBeVisible();
  });

  it("names the chat in both questions, and else says who can hibernate it", async () => {
    const { unmount } = renderSandboxes(<DetailActions sandbox={working} />);
    fireEvent.click(await screen.findByTestId("sandbox-hibernate"));
    let dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent(
      'An agent works in this computer, for the chat "Check 24 orders". A command that it runs now is cut off.',
    );
    expect(dialog).not.toHaveTextContent("Only the person");
    unmount();
    const { unmount: next } = renderSandboxes(
      <DetailActions sandbox={working} />,
    );
    fireEvent.click(await screen.findByTestId("sandbox-delete"));
    expect(screen.getByTestId("sandbox-delete-agent")).toHaveTextContent(
      'for the chat "Check 24 orders"',
    );
    next();
    renderSandboxes(<DetailActions sandbox={computer} />);
    fireEvent.click(await screen.findByTestId("sandbox-hibernate"));
    dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent(
      "Only the person whose agent it is can hibernate it.",
    );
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
