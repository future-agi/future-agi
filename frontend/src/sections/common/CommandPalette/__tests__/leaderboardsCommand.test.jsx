import { describe, expect, it, vi } from "vitest";
import { renderHook } from "@testing-library/react";
import { paths } from "src/routes/paths";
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
  it("hides the Leaderboards navigation command when no leaderboards route is mounted", () => {
    expect(paths.dashboard.leaderboards).toBeUndefined();
    const { result } = renderHook(() => useGlobalCommands(ctx()));
    const leaderboards = result.current.find((c) => c.id === "go.leaderboards");
    expect(leaderboards).toBeUndefined();
    expect(
      result.current.some((c) => c.href === "/dashboard/develop/leaderboards"),
    ).toBe(false);
  });

  it("keeps the mounted Go to commands available", () => {
    const { result } = renderHook(() => useGlobalCommands(ctx()));
    const ids = result.current
      .filter((c) => c.group === "Go to")
      .map((c) => c.id);
    expect(ids).toContain("go.datasets");
    expect(ids).toContain("go.evals");
    expect(ids).toContain("go.settings");
  });
});
