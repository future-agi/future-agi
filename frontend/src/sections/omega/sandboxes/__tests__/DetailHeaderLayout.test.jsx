import React from "react";
import { screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import SandboxPageFrame from "../components/SandboxPageFrame";
import DetailActions from "../detail/DetailActions";
import { renderSandboxes, sandboxView } from "./helpers";
import { workspace } from "./session-mock";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));

// On a phone the buttons of a sandbox ran over each other, and on a tablet
// they pressed its name into a column one word wide.
describe("The header of a sandbox", () => {
  it("lets the buttons wrap, and go below the name instead of squeezing it", () => {
    renderSandboxes(
      <SandboxPageFrame
        title="Shop price checker"
        action={
          <DetailActions
            sandbox={sandboxView({
              actions: { pause: { available: false, reason: "off" } },
            })}
          />
        }
      />,
    );
    const actions = screen.getByTestId("sandbox-page-actions");
    expect(actions).toHaveStyle({ flexWrap: "wrap", maxWidth: "100%" });
    expect(actions).not.toHaveStyle({ flexShrink: "0" });
    expect(actions.parentElement).toHaveStyle({ flexWrap: "wrap" });
    const name = screen.getByRole("heading", { level: 1 }).parentElement;
    expect(name).toHaveStyle({ flex: "1 1 280px", minWidth: "0" });
    // The sentence about Pause sits with the buttons it is about.
    expect(actions).toContainElement(
      screen.getByTestId("sandbox-pause-unavailable"),
    );
  });
});
