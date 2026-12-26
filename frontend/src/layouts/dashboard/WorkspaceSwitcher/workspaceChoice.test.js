import { afterEach, describe, expect, it, vi } from "vitest";
import axios, { endpoints } from "src/utils/axios";
import { requestWorkspaceChoice } from "./workspaceChoice";

describe("requestWorkspaceChoice", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("sends the destination workspace id in X-Workspace-Id header", async () => {
    const postSpy = vi.spyOn(axios, "post").mockResolvedValue({
      data: {
        workspace: { id: "ws-dest", name: "dest", display_name: "Dest" },
        user_role: "admin",
      },
    });
    const controller = new AbortController();

    const choice = await requestWorkspaceChoice(
      "ws-dest",
      "ws-old",
      "/dashboard/develop",
      controller.signal,
    );

    expect(postSpy).toHaveBeenCalledWith(
      endpoints.workspaces.switch,
      { old_workspace_id: "ws-old", new_workspace_id: "ws-dest" },
      {
        signal: controller.signal,
        headers: { "X-Workspace-Id": "ws-dest" },
      },
    );
    expect(choice).toEqual({
      id: "ws-dest",
      name: "dest",
      displayName: "Dest",
      role: "admin",
      landing: "/dashboard/develop",
    });
  });
});
