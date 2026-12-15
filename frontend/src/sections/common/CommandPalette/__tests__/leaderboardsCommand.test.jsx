import { describe, expect, it, vi } from "vitest";
import { renderHook } from "@testing-library/react";
import { useGlobalCommands } from "../providers";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/settings", () => ({
  useSettingsContext: () => ({ onUpdate: vi.fn() }),
}));
vi.mock("src/hooks/useCapabilities", () => ({
  useFeatureAllowed: () => ({ allowed: true }),
}));

const ctx = () => ({
  isDark: false,
  hasTips: false,
  showTips: vi.fn(),
  openSheet: vi.fn(),
  copy: vi.fn(),
  askFalcon: vi.fn(),
  toggleDark: vi.fn(),
});

describe("Go to Leaderboards", () => {
  it("is offered in an ordinary build, not only a prototype one", () => {
    const { result } = renderHook(() => useGlobalCommands(ctx()));
    const leaderboards = result.current.find((c) => c.id === "go.leaderboards");
    expect(leaderboards).toBeDefined();
    expect(leaderboards.label).toBe("Go to Leaderboards");
    expect(leaderboards.group).toBe("Go to");
  });

  it("opens the Leaderboards page", () => {
    const { result } = renderHook(() => useGlobalCommands(ctx()));
    const leaderboards = result.current.find((c) => c.id === "go.leaderboards");
    expect(leaderboards.href).toBe("/dashboard/develop/leaderboards");
  });
});
