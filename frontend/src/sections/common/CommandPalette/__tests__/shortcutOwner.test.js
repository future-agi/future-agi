import { afterEach, describe, expect, it } from "vitest";
import * as owner from "../shortcutOwner";

const {
  activePaletteHost,
  appPaletteOwnsCommandShortcut,
  registerPaletteHost,
} = owner;

const cleanups = [];
const mountHost = (id) => {
  const off = registerPaletteHost(id);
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
  ])("gives Cmd/Ctrl+K to the palette for every target on %s", (path) => {
    window.history.replaceState(null, "", path);
    expect(appPaletteOwnsCommandShortcut()).toBe(false);
    mountHost("dashboard");
    expect(appPaletteOwnsCommandShortcut()).toBe(true);
  });

  it("has no assistant claim on the key at all", () => {
    expect(owner.registerAssistantLauncher).toBeUndefined();
    expect(owner.assistantOwnsCommandShortcut).toBeUndefined();
    expect(owner.registerFalconCommandKOwner).toBeUndefined();
  });

  it("names one active host: the first mounted, then the next when it leaves", () => {
    const offDashboard = mountHost("dashboard");
    mountHost("console");
    expect(activePaletteHost()).toBe("dashboard");
    offDashboard();
    expect(activePaletteHost()).toBe("console");
  });
});
