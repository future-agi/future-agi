import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { renderWithRouter } from "src/utils/test-utils";

const { put, access } = vi.hoisted(() => ({
  put: vi.fn(),
  access: { canEdit: true },
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  default: { put },
}));
vi.mock("../../../../hooks/useSimulationAccess", () => ({
  default: () => access,
}));

const { default: RunMarkMenu } = await import("../page/RunMarkMenu");
const { runMarkOf } = await import("src/api/simulate-environments/runMarks");

const show = (mark: "bridge" | "baseline" | null) =>
  renderWithRouter(
    <QueryClientProvider client={new QueryClient()}>
      <RunMarkMenu executionId="run-1" mark={mark} />
    </QueryClientProvider>,
    { route: "/" },
  );

beforeEach(() => {
  put.mockReset().mockResolvedValue({ data: {} });
  access.canEdit = true;
});

describe("RunMarkMenu", () => {
  it("marks a run as a bridge run", async () => {
    show(null);
    await userEvent.click(screen.getByRole("button", { name: "Mark run" }));
    await userEvent.click(screen.getByRole("menuitem", { name: /Bridge run/ }));
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith(
        "/simulate/v3/test-executions/run-1/comparison-mark/",
        { kind: "bridge" },
      ),
    );
  });

  it("names the mark it has, and clears it", async () => {
    show("baseline");
    await userEvent.click(screen.getByRole("button", { name: "New baseline" }));
    await userEvent.click(screen.getByRole("menuitem", { name: "Clear mark" }));
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith(expect.any(String), { kind: null }),
    );
  });

  it("is locked for a viewer", () => {
    access.canEdit = false;
    show(null);
    expect(screen.getByRole("button", { name: "Mark run" })).toBeDisabled();
  });
});

describe("runMarkOf", () => {
  it("tells no mark from a server that keeps none", () => {
    expect(runMarkOf({})).toBeUndefined();
    expect(runMarkOf({ comparison_mark: null })).toBeNull();
    expect(runMarkOf({ comparison_mark: { kind: "bridge" } })).toBe("bridge");
  });
});
