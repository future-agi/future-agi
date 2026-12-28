import React from "react";
import { describe, expect, it, vi } from "vitest";
import { onlineManager } from "@tanstack/react-query";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";

import SnapshotsTab from "../detail/SnapshotsTab";
import { renderSandboxes, sandboxView } from "./helpers";

function makeSnapshot(id, createdAt) {
  return {
    id,
    createdAt,
    mode: "filesystem",
    retentionDays: 14,
    statement: "Restores workspace files.",
    contentAddress: { sha256: `sha256-${id}`, artifactId: `art-${id}` },
  };
}

describe("deleting snapshots", () => {
  it("deletes a snapshot via confirmation dialog and refetches", async () => {
    const snaps = [makeSnapshot("snap-1", "2026-12-18T10:00:00Z")];
    const deleteSnapshot = vi.fn().mockResolvedValue({ deleted: true });
    const snapshots = vi
      .fn()
      .mockResolvedValueOnce(snaps)
      .mockResolvedValue([]);

    renderSandboxes(
      <SnapshotsTab
        sandbox={sandboxView({ id: "sbx-1", name: "dev-box", state: "active" })}
      />,
      { api: { snapshots, deleteSnapshot } },
    );

    const delBtn = await screen.findByTestId("snapshot-delete");
    fireEvent.click(delBtn);

    const confirmBtn = await screen.findByTestId("snapshot-delete-confirm");
    fireEvent.click(confirmBtn);

    await waitFor(() => {
      expect(deleteSnapshot).toHaveBeenCalledWith("sbx-1", "snap-1");
    });
    await waitFor(() => {
      expect(snapshots.mock.calls.length).toBeGreaterThanOrEqual(2);
    });
  });

  /** A sandbox with three snapshots, whose list shows what was deleted. */
  function three(overrides = {}) {
    let kept = [
      makeSnapshot("snap-newest", "2026-12-18T11:00:00Z"),
      makeSnapshot("snap-older", "2026-12-10T11:00:00Z"),
      makeSnapshot("snap-oldest", "2026-12-01T11:00:00Z"),
    ];
    const forget = (id) => {
      if (!kept.some((snapshot) => snapshot.id === id))
        throw Object.assign(new Error("Snapshot not found."), {
          state: "not-found",
          status: 404,
        });
      kept = kept.filter((snapshot) => snapshot.id !== id);
      return { deleted: true };
    };
    const api = {
      snapshots: vi.fn(async () => kept),
      deleteSnapshot: vi.fn(async (_sandboxId, id) => forget(id)),
      ...overrides,
    };
    renderSandboxes(
      <SnapshotsTab
        sandbox={sandboxView({ id: "sbx-1", name: "dev-box", state: "active" })}
      />,
      { api },
    );
    return { api, forget };
  }
  async function askToKeep(newest) {
    await screen.findByTestId("snapshots-list");
    fireEvent.change(screen.getByTestId("snapshot-retention-keep"), {
      target: { value: newest },
    });
    fireEvent.click(screen.getByTestId("snapshot-retention-apply"));
    return screen.findByTestId("snapshot-prune-dialog");
  }

  it("says that old snapshots are deleted once, now, and asks first", async () => {
    const { api } = three();
    await screen.findByTestId("snapshots-list");
    const panel = screen.getByTestId("snapshot-retention-panel");
    expect(panel).toHaveTextContent("Delete old snapshots now");
    expect(panel).toHaveTextContent(
      "This happens once. Snapshots taken later are not deleted by it.",
    );
    expect(panel).not.toHaveTextContent(/policy/i);
    const dialog = await askToKeep("1");
    expect(dialog).toHaveTextContent("Delete 2 snapshots?");
    expect(api.deleteSnapshot).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("snapshot-prune-confirm"));
    expect(await screen.findByText("Deleted 2 snapshots.")).toBeInTheDocument();
    // The oldest goes first: when it stops halfway, the newer ones are left.
    expect(api.deleteSnapshot.mock.calls).toEqual([
      ["sbx-1", "snap-oldest"],
      ["sbx-1", "snap-older"],
    ]);
    await waitFor(() =>
      expect(screen.getAllByTestId("snapshot-row")).toHaveLength(1),
    );
  });

  it("goes on when a teammate has deleted one of them meanwhile", async () => {
    const { api, forget } = three();
    await askToKeep("1");
    forget("snap-older");
    fireEvent.click(screen.getByTestId("snapshot-prune-confirm"));
    expect(
      await screen.findByText("Deleted 1 snapshot. 1 was already gone."),
    ).toBeInTheDocument();
    expect(api.deleteSnapshot.mock.calls).toEqual([["sbx-1", "snap-oldest"]]);
    await waitFor(() =>
      expect(screen.getAllByTestId("snapshot-row")).toHaveLength(1),
    );
  });

  it("goes on after one that fails, says how many are left and tries only those again", async () => {
    const { api, forget } = three();
    api.deleteSnapshot.mockImplementationOnce(async () => {
      throw new Error("The server had a problem.");
    });
    await askToKeep("1");
    fireEvent.click(screen.getByTestId("snapshot-prune-confirm"));
    expect(await screen.findByTestId("snapshot-prune-error")).toHaveTextContent(
      "Deleted 1 snapshot. 1 snapshot could not be deleted: The server had a problem.",
    );
    expect(screen.getByTestId("snapshot-prune-dialog")).toHaveTextContent(
      "Delete 1 snapshot?",
    );
    api.deleteSnapshot.mockClear();
    api.deleteSnapshot.mockImplementation(async (_sandboxId, id) => forget(id));
    fireEvent.click(screen.getByTestId("snapshot-prune-confirm"));
    await waitFor(() =>
      expect(api.deleteSnapshot.mock.calls).toEqual([["sbx-1", "snap-oldest"]]),
    );
    await waitFor(() =>
      expect(screen.queryByTestId("snapshot-prune-dialog")).toBeNull(),
    );
  });

  it("keeps the newest one also when the list has changed since the question", async () => {
    const { api, forget } = three();
    await askToKeep("1");
    forget("snap-newest");
    fireEvent.click(screen.getByTestId("snapshot-prune-confirm"));
    expect(
      await screen.findByText(
        "Deleted 1 snapshot. 1 snapshot is among the newest now and stayed.",
      ),
    ).toBeInTheDocument();
    expect(api.deleteSnapshot.mock.calls).toEqual([["sbx-1", "snap-oldest"]]);
  });

  it("keeps the newest one also on Try again", async () => {
    const { api, forget } = three();
    api.deleteSnapshot.mockImplementation(async () => {
      throw Object.assign(new Error("Busy."), { status: 503 });
    });
    await askToKeep("1");
    fireEvent.click(screen.getByTestId("snapshot-prune-confirm"));
    expect(await screen.findByTestId("snapshot-prune-error")).toHaveTextContent(
      "2 snapshots could not be deleted: Busy.",
    );
    forget("snap-newest");
    api.deleteSnapshot.mockClear();
    api.deleteSnapshot.mockImplementation(async (_sandboxId, id) => forget(id));
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await screen.findByText(/among the newest now and stayed/);
    expect(api.deleteSnapshot.mock.calls).toEqual([["sbx-1", "snap-oldest"]]);
  });

  it("deletes nothing when the list can't be read", async () => {
    const { api } = three();
    await askToKeep("1");
    api.snapshots.mockRejectedValueOnce(new Error("The server had a problem."));
    fireEvent.click(screen.getByTestId("snapshot-prune-confirm"));
    expect(await screen.findByTestId("snapshot-prune-error")).toHaveTextContent(
      "The list of snapshots could not be read, so nothing was deleted. The server had a problem.",
    );
    expect(api.deleteSnapshot).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Try again" })).toBeEnabled();
  });

  it("stops when it is not allowed, and says how many were not tried", async () => {
    const { api } = three();
    api.deleteSnapshot.mockImplementation(async () => {
      throw Object.assign(new Error("Only its creator can change it."), {
        status: 403,
      });
    });
    await askToKeep("1");
    fireEvent.click(screen.getByTestId("snapshot-prune-confirm"));
    expect(await screen.findByTestId("snapshot-prune-error")).toHaveTextContent(
      "1 snapshot could not be deleted: Only its creator can change it. The other 1 was not tried.",
    );
    expect(api.deleteSnapshot).toHaveBeenCalledTimes(1);
  });

  it("stays open and says how many were not tried when the refused one is gone too", async () => {
    const { api, forget } = three();
    api.deleteSnapshot.mockImplementation(async (_sandboxId, id) => {
      // A teammate was quicker, and this person may not delete here.
      forget(id);
      throw Object.assign(new Error("Only its creator can change it."), {
        status: 403,
      });
    });
    await askToKeep("1");
    fireEvent.click(screen.getByTestId("snapshot-prune-confirm"));
    expect(await screen.findByTestId("snapshot-prune-error")).toHaveTextContent(
      "1 snapshot was already gone. 1 snapshot was not tried: Only its creator can change it.",
    );
    expect(screen.getByTestId("snapshot-prune-dialog")).toHaveTextContent(
      "Delete 1 snapshot?",
    );
  });

  it("runs once on a double-click", async () => {
    const { api } = three();
    await askToKeep("1");
    const confirm = screen.getByTestId("snapshot-prune-confirm");
    // Both clicks come before the page is drawn again.
    act(() => {
      confirm.click();
      confirm.click();
    });
    await screen.findByText("Deleted 2 snapshots.");
    expect(api.deleteSnapshot).toHaveBeenCalledTimes(2);
  });

  it("says that it reads the list first, and nothing is deleted without one", async () => {
    const { api } = three();
    await askToKeep("1");
    let answer;
    api.snapshots.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
    );
    fireEvent.click(screen.getByTestId("snapshot-prune-confirm"));
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Checking the list…",
    );
    await act(async () => answer(Promise.reject(new Error("No list."))));
    expect(await screen.findByTestId("snapshot-prune-error")).toHaveTextContent(
      "so nothing was deleted. No list.",
    );
    expect(api.deleteSnapshot).not.toHaveBeenCalled();
  });

  it("doesn't say that nothing was deleted when an earlier try deleted some", async () => {
    const { api } = three();
    api.deleteSnapshot.mockImplementationOnce(async () => {
      throw Object.assign(new Error("Busy."), { status: 503 });
    });
    await askToKeep("1");
    fireEvent.click(screen.getByTestId("snapshot-prune-confirm"));
    expect(await screen.findByTestId("snapshot-prune-error")).toHaveTextContent(
      "Deleted 1 snapshot. 1 snapshot could not be deleted: Busy.",
    );
    api.snapshots.mockRejectedValueOnce(new Error("The server had a problem."));
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() =>
      expect(screen.getByTestId("snapshot-prune-error")).toHaveTextContent(
        "so nothing more was deleted.",
      ),
    );
  });

  it("says when nobody knows whether some were deleted", async () => {
    const { api, forget } = three();
    await askToKeep("1");
    let away = false;
    const lost = new Error("No connection.");
    api.deleteSnapshot.mockImplementation(async (_sandboxId, id) => {
      forget(id);
      away = true;
      throw lost;
    });
    const read = api.snapshots.getMockImplementation();
    api.snapshots.mockImplementation(async () => {
      if (away) throw lost;
      return read();
    });
    fireEvent.click(screen.getByTestId("snapshot-prune-confirm"));
    const error = await screen.findByTestId("snapshot-prune-error");
    expect(error).toHaveTextContent(
      "It is not known whether 2 snapshots were deleted: No connection.",
    );
    expect(error).not.toHaveTextContent("could not be deleted");
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() =>
      expect(screen.getByTestId("snapshot-prune-error")).toHaveTextContent(
        "The list of snapshots could not be read. No connection.",
      ),
    );
    away = false;
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() =>
      expect(screen.queryByTestId("snapshot-prune-dialog")).toBeNull(),
    );
    expect(api.deleteSnapshot).toHaveBeenCalledTimes(2);
  });

  it("says that some may still be deleted when the server takes too long", async () => {
    const tooLong = Object.assign(new Error("Omega took too long to answer."), {
      status: 504,
    });
    const { api, forget } = three();
    api.deleteSnapshot.mockImplementationOnce(async () => {
      throw tooLong;
    });
    await askToKeep("1");
    fireEvent.click(screen.getByTestId("snapshot-prune-confirm"));
    const error = await screen.findByTestId("snapshot-prune-error");
    expect(error).toHaveTextContent(
      "Deleted 1 snapshot. 1 snapshot may still be deleted: the server is taking longer than usual. Look at the list again in a few minutes.",
    );
    expect(error).not.toHaveTextContent("could not be deleted");
    fireEvent.click(screen.getAllByRole("button", { name: "Close" })[0]);
    await waitFor(() =>
      expect(screen.queryByTestId("snapshot-prune-dialog")).toBeNull(),
    );

    api.deleteSnapshot.mockRejectedValueOnce(tooLong);
    fireEvent.click(screen.getAllByTestId("snapshot-delete")[0]);
    fireEvent.click(await screen.findByTestId("snapshot-delete-confirm"));
    expect(
      await screen.findByTestId("snapshot-delete-error"),
    ).toHaveTextContent(/^This snapshot may still be deleted: /);
    forget("snap-newest");
  });

  it("gives each different reason once", async () => {
    const { api } = three();
    const reasons = ["Reason one.", "Reason two."];
    api.deleteSnapshot.mockImplementation(async () => {
      throw Object.assign(new Error(reasons.shift()), { status: 500 });
    });
    await askToKeep("1");
    fireEvent.click(screen.getByTestId("snapshot-prune-confirm"));
    expect(await screen.findByTestId("snapshot-prune-error")).toHaveTextContent(
      "2 snapshots could not be deleted: Reason one. Reason two.",
    );
  });

  it("says why it stopped, also when another one failed for another reason", async () => {
    const answers = [
      Object.assign(new Error("Broken."), { status: 500 }),
      Object.assign(new Error("Not allowed any more."), { status: 403 }),
    ];
    three({
      // The second one is gone by the time the list is read again.
      snapshots: vi.fn(async () => [
        makeSnapshot("snap-newest", "2026-12-18T11:00:00Z"),
        makeSnapshot("snap-older", "2026-12-10T11:00:00Z"),
        ...(answers.length > 0
          ? [makeSnapshot("snap-second", "2026-12-05T11:00:00Z")]
          : []),
        makeSnapshot("snap-oldest", "2026-12-01T11:00:00Z"),
      ]),
      deleteSnapshot: vi.fn(async () => {
        throw answers.shift();
      }),
    });
    await askToKeep("1");
    fireEvent.click(screen.getByTestId("snapshot-prune-confirm"));
    expect(await screen.findByTestId("snapshot-prune-error")).toHaveTextContent(
      "1 snapshot was already gone. 1 snapshot could not be deleted: Broken. The other 1 was not tried: Not allowed any more.",
    );
  });

  it("closes when those it did not try are gone too", async () => {
    const { api, forget } = three();
    api.deleteSnapshot.mockImplementation(async () => {
      // A teammate has deleted both meanwhile.
      forget("snap-older");
      forget("snap-oldest");
      throw Object.assign(new Error("Only its creator can change it."), {
        status: 403,
      });
    });
    await askToKeep("1");
    fireEvent.click(screen.getByTestId("snapshot-prune-confirm"));
    expect(
      await screen.findByText("2 snapshots were already gone."),
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.queryByTestId("snapshot-prune-dialog")).toBeNull(),
    );
    expect(api.deleteSnapshot).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["snapshot-prune-confirm", "snapshot-prune-error"],
    ["snapshot-delete-confirm", "snapshot-delete-error"],
  ])(
    "without a connection it fails at once and deletes nothing later (%s)",
    async (confirm, error) => {
      const { api } = three();
      if (confirm === "snapshot-prune-confirm") await askToKeep("1");
      else {
        await screen.findByTestId("snapshots-list");
        fireEvent.click(screen.getAllByTestId("snapshot-delete")[0]);
      }
      const remove = api.deleteSnapshot.getMockImplementation();
      const read = api.snapshots.getMockImplementation();
      const lost = async () => {
        throw new Error("No connection.");
      };
      try {
        act(() => onlineManager.setOnline(false));
        api.snapshots.mockImplementation(lost);
        api.deleteSnapshot.mockImplementation(lost);
        fireEvent.click(await screen.findByTestId(confirm));
        expect(await screen.findByTestId(error)).toHaveTextContent(
          "No connection.",
        );
        expect(screen.getByRole("button", { name: "Cancel" })).toBeEnabled();
        api.snapshots.mockImplementation(read);
        api.deleteSnapshot.mockImplementation(remove);
      } finally {
        api.deleteSnapshot.mockClear();
        act(() => onlineManager.setOnline(true));
      }
      await waitFor(() =>
        expect(screen.getAllByTestId("snapshot-row")).toHaveLength(3),
      );
      expect(api.deleteSnapshot).not.toHaveBeenCalled();
    },
  );

  it("deletes one snapshot once on a double-click", async () => {
    const { api } = three();
    fireEvent.click((await screen.findAllByTestId("snapshot-delete"))[1]);
    const confirm = await screen.findByTestId("snapshot-delete-confirm");
    // Both clicks come before the page is drawn again.
    act(() => {
      confirm.click();
      confirm.click();
    });
    expect(await screen.findByText("Snapshot deleted.")).toBeInTheDocument();
    expect(api.deleteSnapshot).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(/already gone/)).toBeNull();
  });

  it("does not go on with a number it can't use", async () => {
    three();
    await screen.findByTestId("snapshots-list");
    fireEvent.change(screen.getByTestId("snapshot-retention-ttl"), {
      target: { value: "1" },
    });
    expect(screen.getByTestId("snapshot-retention-apply")).toBeEnabled();
    fireEvent.change(screen.getByTestId("snapshot-retention-keep"), {
      target: { value: "1.5" },
    });
    expect(screen.getByTestId("snapshot-retention-apply")).toBeDisabled();
    expect(screen.getByTestId("snapshot-retention-note")).toHaveTextContent(
      '"Always keep the newest" takes a whole number, such as 3.',
    );
  });

  it("takes a snapshot off the page that was already deleted elsewhere", async () => {
    const { forget } = three();
    fireEvent.click((await screen.findAllByTestId("snapshot-delete"))[1]);
    forget("snap-older");
    fireEvent.click(await screen.findByTestId("snapshot-delete-confirm"));
    expect(
      await screen.findByText("1 snapshot was already gone."),
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getAllByTestId("snapshot-row")).toHaveLength(2),
    );
    expect(screen.queryByTestId("snapshot-delete-dialog")).toBeNull();
  });

  it("doesn't call a snapshot deleted when neither the deletion nor the list was answered", async () => {
    const lost = Object.assign(
      new Error("Your browser couldn't reach Omega."),
      {
        state: "unavailable",
      },
    );
    const { api, forget } = three();
    await screen.findByTestId("snapshots-list");
    api.deleteSnapshot.mockRejectedValueOnce(lost);
    fireEvent.click(screen.getAllByTestId("snapshot-delete")[0]);
    await screen.findByTestId("snapshot-delete-dialog");
    api.snapshots.mockRejectedValueOnce(lost);
    fireEvent.click(screen.getByTestId("snapshot-delete-confirm"));

    expect(
      await screen.findByTestId("snapshot-delete-error"),
    ).toHaveTextContent(
      "It is not known whether this snapshot was deleted. Your browser couldn't reach Omega.",
    );
    expect(screen.queryByText("Snapshot deleted.")).toBeNull();

    // It was, as the next try finds out.
    forget("snap-newest");
    fireEvent.click(screen.getByTestId("snapshot-delete-confirm"));
    expect(
      await screen.findByText("1 snapshot was already gone."),
    ).toBeInTheDocument();
  });

  it("preserves the read-only guard for agent-run sandboxes without fetching or showing controls", () => {
    const snapshots = vi.fn().mockResolvedValue([]);
    renderSandboxes(
      <SnapshotsTab
        sandbox={sandboxView({
          id: "sbx-run",
          name: "run-box",
          readOnly: true,
          origin: "agent_run",
        })}
      />,
      { api: { snapshots } },
    );

    expect(screen.getByText("Snapshots belong to the run")).toBeInTheDocument();
    expect(screen.queryByTestId("snapshot-take")).toBeNull();
    expect(screen.queryByTestId("snapshot-retention-panel")).toBeNull();
    expect(screen.queryByTestId("snapshot-delete")).toBeNull();
    expect(snapshots).not.toHaveBeenCalled();
  });
});
