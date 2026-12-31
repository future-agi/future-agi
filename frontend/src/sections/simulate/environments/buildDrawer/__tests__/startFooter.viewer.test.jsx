// The MCP and container image forms end in StartFooter. A build is refused for
// a Viewer, so its button is off and says so, as in the other setup forms.
import { describe, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { fireEvent, render, screen } from "src/utils/test-utils";
import { StartFooter } from "../starts/startBits";

// The test setup lets everyone edit; the real rule is what is tested here.
vi.unmock("src/sections/simulate/environments/hooks/useSimulationAccess");

const REASON = "You don't have permission to create environments.";
const show = (role, onClick = vi.fn()) => {
  render(
    <AuthContext.Provider value={{ authenticated: true, role }}>
      <StartFooter hint="4 checks run first." onClick={onClick} />
    </AuthContext.Provider>,
  );
  return screen.getByRole("button", { name: "Build environment" });
};

describe("StartFooter by role", () => {
  it.each(["workspace_viewer", "Viewer"])("is off for %s", (role) => {
    expect(show(role)).toBeDisabled();
    expect(screen.getByText(REASON)).toBeInTheDocument();
  });

  // Undefined: the role has not loaded yet.
  it.each(["workspace_member", "Member", undefined])(
    "builds for %s",
    (role) => {
      const onClick = vi.fn();
      fireEvent.click(show(role, onClick));
      expect(onClick).toHaveBeenCalledTimes(1);
      expect(screen.queryByText(REASON)).toBeNull();
    },
  );
});
