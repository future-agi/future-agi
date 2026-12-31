import type { ComponentProps } from "react";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { renderWithRouter } from "src/utils/test-utils";

const { access } = vi.hoisted(() => ({ access: { canEdit: true } }));
vi.mock("../../../../hooks/useSimulationAccess", () => ({
  default: () => access,
}));

const { default: RunMoreMenu } = await import("../page/RunMoreMenu");

type Props = ComponentProps<typeof RunMoreMenu>;
const mutate = vi.fn();
const request = (isPending = false) =>
  ({ mutate, isPending }) as unknown as Props["exportRun"];

const show = async (props: Partial<Props> = {}) => {
  renderWithRouter(
    <RunMoreMenu
      exportRun={request()}
      query={{ search: "refund" }}
      hasStepTrajectories={false}
      live={false}
      {...props}
    />,
    { route: "/" },
  );
  await userEvent.click(screen.getByRole("button", { name: "More actions" }));
};
const items = () => screen.getAllByRole("menuitem");

beforeEach(() => {
  mutate.mockReset();
  access.canEdit = true;
});

describe("RunMoreMenu", () => {
  it("lists the coding agent first, then every export", async () => {
    await show({ onCodingAgent: vi.fn(), hasStepTrajectories: true });
    expect(items().map((one) => one.textContent)).toEqual([
      expect.stringContaining("Fix with your coding agent"),
      expect.stringContaining("Export CSV"),
      expect.stringContaining("Export RLDS (JSONL)"),
      expect.stringContaining("Export SFT (JSONL)"),
    ]);
  });

  it("holds only the CSV export where the run offers nothing else", async () => {
    await show();
    expect(items().map((one) => one.textContent)).toEqual([
      expect.stringContaining("Export CSV"),
    ]);
  });

  it("exports what the table shows and closes", async () => {
    await show();
    await userEvent.click(items()[0]);
    expect(mutate).toHaveBeenCalledWith({
      query: { search: "refund" },
      format: "csv",
    });
    expect(screen.queryByRole("menu")).toBeNull();
  });

  it("greys out every export for a viewer, with the reason, and leaves the brief usable", async () => {
    access.canEdit = false;
    await show({ onCodingAgent: vi.fn(), hasStepTrajectories: true });
    const [codingAgent, ...exports] = items();
    expect(codingAgent).not.toHaveAttribute("aria-disabled");
    expect(exports).toHaveLength(3);
    for (const one of exports) {
      expect(one).toHaveAttribute("aria-disabled", "true");
      expect(one).toHaveTextContent(
        "You don't have permission to export run results.",
      );
    }
  });

  it.each([
    [
      "a live run",
      { live: true },
      "Wait for this run to finish before exporting.",
    ],
    [
      "a run that didn't load",
      { loadError: true },
      "This run couldn’t be loaded.",
    ],
    ["an export on its way", { exportRun: request(true) }, "Exporting…"],
  ])(
    "says why the export is greyed out on %s",
    async (_label, props, reason) => {
      await show(props);
      expect(items()[0]).toHaveAttribute("aria-disabled", "true");
      expect(items()[0]).toHaveTextContent(reason);
    },
  );

  it("shows an export on its way while the menu is closed", async () => {
    renderWithRouter(
      <RunMoreMenu
        exportRun={request(true)}
        query={null}
        hasStepTrajectories={false}
        live={false}
      />,
      { route: "/" },
    );
    expect(
      screen.getByRole("button", { name: "More actions" }),
    ).toHaveAttribute("aria-busy", "true");
  });
});
