import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { render } from "src/utils/test-utils";
import SyncVersionButton from "../SyncVersionButton";

const mutate = vi.hoisted(() => vi.fn());
vi.mock("src/api/agents/agentDetail", () => ({
  useChangeVersion: () => ({ mutate, isPending: false }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const riley = { id: "agent-1", name: "Riley", source: "vapi" };

describe("SyncVersionButton", () => {
  it("syncs a platform agent and picks the version that matches it, new or not", async () => {
    const onSynced = vi.fn();
    render(<SyncVersionButton agent={riley} onSynced={onSynced} />);
    const sync = screen.getByRole("button", { name: "Sync from Vapi" });

    mutate.mockImplementationOnce((body, { onSuccess }) =>
      onSuccess({ version: { id: "ver-2", version_name_display: "v2" } }),
    );
    await userEvent.click(sync);
    expect(mutate.mock.lastCall[0]).toEqual({ kind: "sync" });
    expect(onSynced).toHaveBeenCalledWith("ver-2");

    mutate.mockImplementationOnce((body, { onSuccess }) =>
      onSuccess({
        up_to_date: true,
        version: { id: "ver-2", version_name_display: "v2" },
      }),
    );
    await userEvent.click(sync);
    expect(onSynced).toHaveBeenCalledTimes(2);
    expect(onSynced).toHaveBeenLastCalledWith("ver-2");
  });

  it("offers nothing for an agent that can't be synced", () => {
    render(
      <SyncVersionButton
        agent={{ ...riley, source: "phone" }}
        onSynced={vi.fn()}
      />,
    );
    expect(screen.queryByRole("button")).toBeNull();
  });
});
