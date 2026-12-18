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
  it("opens the mounted Leaderboards page", () => {
    expect(paths.dashboard.leaderboards).toBe(
      "/dashboard/develop/leaderboards",
    );
    const { result } = renderHook(() => useGlobalCommands(ctx()));
    const leaderboards = result.current.find((c) => c.id === "go.leaderboards");
    expect(leaderboards?.href).toBe(paths.dashboard.leaderboards);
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
