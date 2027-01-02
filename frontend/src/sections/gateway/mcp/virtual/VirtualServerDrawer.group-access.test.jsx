import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import VirtualServerDrawer from "./VirtualServerDrawer";

const mockMutateAsync = vi.fn();

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true, disabledReason: "" }),
}));
vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({ isError: false, data: { features: { approvals: false } } }),
}));
vi.mock("../hooks/useMCPConfigPatch", () => ({
  useMCPConfigPatch: () => ({
    mutateAsync: mockMutateAsync,
    isPending: false,
  }),
}));
vi.mock("../hooks/useMCPReleaseFeatures", () => ({
  useMCPWriteHold: () => ({ held: false, reason: "" }),
}));

describe("VirtualServerDrawer workspace group access selector", () => {
  beforeEach(() => {
    mockMutateAsync.mockReset();
    mockMutateAsync.mockResolvedValue({ gateway_synced: true });
  });

  it("renders workspace groups selector, reads back stored groups, and persists group access alongside keys", async () => {
    const onClose = vi.fn();
    render(
      <ThemeProvider theme={createTheme()}>
        <VirtualServerDrawer
          open
          onClose={onClose}
          slug="eng-bundle"
          entry={{
            title: "Engineering Bundle",
            members: ["github"],
            naming: "prefixed",
            access: {
              keys: ["key_1"],
              users: ["user-direct-1", "group:ws-eng"],
            },
          }}
          gatewayId="gw-1"
          baseUrl="https://gateway.example.test"
          serverIds={["github"]}
          tools={[]}
          keys={[{ gatewayKeyId: "key_1", name: "CI Key" }]}
          groups={[
            { id: "ws-eng", name: "Engineering Team" },
            { id: "ws-sec", name: "Security Team" },
          ]}
          takenSlugs={["eng-bundle"]}
        />
      </ThemeProvider>,
    );

    const groupInput = screen.getByLabelText("Workspace groups / teams");
    expect(groupInput).toBeInTheDocument();
    // Stored group is read back with its human label.
    expect(screen.getByText("Engineering Team")).toBeInTheDocument();
    // Stored direct user is still noted as kept (not double-counting the group).
    expect(
      screen.getByText("Kept as configured: 1 user ids."),
    ).toBeInTheDocument();

    // Select a second workspace group ("Security Team") and save.
    fireEvent.mouseDown(groupInput);
    fireEvent.click(await screen.findByText("Security Team"));
    fireEvent.click(screen.getByRole("button", { name: /save/i }));

    await waitFor(() => {
      expect(mockMutateAsync).toHaveBeenCalledTimes(1);
    });

    const patchArg = mockMutateAsync.mock.calls[0][0];
    expect(patchArg.virtual_servers["eng-bundle"].access).toEqual({
      keys: ["key_1"],
      agents: null,
      users: ["user-direct-1", "group:ws-eng", "group:ws-sec"],
      default_for_org: null,
    });
  });
});
