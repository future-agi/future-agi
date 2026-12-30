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

const { default: RunMoreMenu } = await import("../page/RunMoreMenu");
const { runMarkOf } = await import("src/api/simulate-environments/runMarks");

type Props = React.ComponentProps<typeof RunMoreMenu>;
const mutate = vi.fn();
const show = async (props: Partial<Props> = {}) => {
  renderWithRouter(
    <QueryClientProvider client={new QueryClient()}>
      <RunMoreMenu
        executionId="run-1"
        exportRun={
          { mutate, isPending: false } as unknown as Props["exportRun"]
        }
        query={null}
        hasStepTrajectories={false}
        live={false}
        {...props}
      />
    </QueryClientProvider>,
    { route: "/" },
  );
  await userEvent.click(screen.getByRole("button", { name: "More actions" }));
};
const item = (name: RegExp | string) => screen.getByRole("menuitem", { name });

beforeEach(() => {
  put.mockReset().mockResolvedValue({ data: {} });
  access.canEdit = true;
});

describe("RunMoreMenu", () => {
  it("marks a run as a bridge run", async () => {
    await show({ mark: null });
    await userEvent.click(item(/Mark as bridge run/));
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith(
        "/simulate/v3/test-executions/run-1/comparison-mark/",
        { kind: "bridge" },
      ),
    );
  });

  it("clears the mark a run has", async () => {
    await show({ mark: "baseline" });
    await userEvent.click(item("Clear mark"));
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith(expect.any(String), { kind: null }),
    );
  });

  it("says why a viewer can't export or mark", async () => {
    access.canEdit = false;
    await show({ mark: null });
    for (const [name, reason] of [
      [/Export CSV/, "You don't have permission to export run results."],
      [/Mark as bridge/, "You don't have permission to edit this environment."],
    ] as const) {
      expect(item(name)).toHaveAttribute("aria-disabled", "true");
      expect(item(name)).toHaveTextContent(reason);
    }
  });

  it("leaves out marks and the coding agent where the run doesn't offer them", async () => {
    await show();
    expect(
      screen.getAllByRole("menuitem").map((one) => one.textContent),
    ).toEqual([expect.stringContaining("Export CSV")]);
  });
});

describe("runMarkOf", () => {
  it("tells no mark from a server that keeps none", () => {
    expect(runMarkOf({})).toBeUndefined();
    expect(runMarkOf({ comparison_mark: null })).toBeNull();
    expect(runMarkOf({ comparison_mark: { kind: "bridge" } })).toBe("bridge");
  });
});
