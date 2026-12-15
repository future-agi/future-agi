import { afterEach, describe, expect, it } from "vitest";
import * as owner from "../shortcutOwner";

const {
  activePaletteHost,
  appPaletteOwnsCommandShortcut,
  commandKOwner,
  registerFalconLauncher,
  registerPaletteHost,
} = owner;

const cleanups = [];
const mountHost = (id) => {
  const off = registerPaletteHost(id);
  cleanups.push(off);
  return off;
};
const mountFalconLauncher = () => {
  const off = registerFalconLauncher("falcon-fab");
  cleanups.push(off);
  return off;
};

afterEach(() => {
  cleanups.splice(0).forEach((off) => off());
  document.body.replaceChildren();
});

describe("command shortcut ownership", () => {
  it.each([
    "/dashboard/develop",
    "/dashboard/develop/dataset-1",
    "/dashboard/gateway",
    "/dashboard/settings/billing",
    "/dashboard/observe",
    "/dashboard/console/chat",
  ])("has a mounted palette answer the palette shortcuts on %s", (path) => {
    window.history.replaceState(null, "", path);
    expect(appPaletteOwnsCommandShortcut()).toBe(false);
    mountHost("dashboard");
    expect(appPaletteOwnsCommandShortcut()).toBe(true);
  });

  it("gives plain Cmd/Ctrl+K to a mounted Falcon AI launcher where Falcon is allowed", () => {
    mountFalconLauncher();
    expect(commandKOwner({ falconAllowed: true, paletteOpen: false })).toBe(
      "falcon",
    );
    expect(commandKOwner({ falconAllowed: false, paletteOpen: false })).toBe(
      "palette",
    );
  });

  it("keeps plain Cmd/Ctrl+K for the palette where no Falcon AI launcher is mounted", () => {
    expect(commandKOwner({ falconAllowed: true, paletteOpen: false })).toBe(
      "palette",
    );
    const offLauncher = mountFalconLauncher();
    offLauncher();
    expect(commandKOwner({ falconAllowed: true, paletteOpen: false })).toBe(
      "palette",
    );
  });

  it("gives plain Cmd/Ctrl+K to an open palette, so it closes", () => {
    mountFalconLauncher();
    expect(commandKOwner({ falconAllowed: true, paletteOpen: true })).toBe(
      "palette",
    );
    expect(commandKOwner({ falconAllowed: false, paletteOpen: true })).toBe(
      "palette",
    );
  });

  it("names one active host: the first mounted, then the next when it leaves", () => {
    const offDashboard = mountHost("dashboard");
    mountHost("console");
    expect(activePaletteHost()).toBe("dashboard");
    offDashboard();
    expect(activePaletteHost()).toBe("console");
  });
});
