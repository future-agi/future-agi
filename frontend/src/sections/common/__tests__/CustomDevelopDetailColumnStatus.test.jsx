import { describe, it, expect, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { CustomDevelopDetailColumn } from "../CustomDevelopDetailColumn";
import { evalColumnStatusTitle } from "../evalColumnStatusTitle";

vi.mock("src/components/iconify", () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ icon, ...rest }) => <span data-icon={icon} {...rest} />,
}));

vi.mock("src/components/svg-color", () => ({
  default: () => null,
}));

const renderHeader = (col) =>
  render(
    <CustomDevelopDetailColumn
      displayName={col.name}
      col={col}
      showColumnMenu={() => {}}
      hideMenu
      eGridHeader={{ style: {} }}
      api={{ setColumnWidths: () => {} }}
    />,
  );

describe("evalColumnStatusTitle", () => {
  it("adds the error count when the grid sends it", () => {
    expect(
      evalColumnStatusTitle("Failed", { error_count: 50, cell_count: 50 }),
    ).toBe("Failed: 50 of 50 cells errored");
    expect(
      evalColumnStatusTitle("Partially completed", {
        error_count: 3,
        cell_count: 8,
      }),
    ).toBe("Partially completed: 3 of 8 cells errored");
    expect(
      evalColumnStatusTitle("Failed", { error_count: 1, cell_count: 1 }),
    ).toBe("Failed: 1 of 1 cell errored");
  });

  it("keeps the plain label without counts", () => {
    expect(evalColumnStatusTitle("Failed", undefined)).toBe("Failed");
    expect(evalColumnStatusTitle("Failed", { run_prompt: false })).toBe(
      "Failed",
    );
  });
});

describe("CustomDevelopDetailColumn evaluation status", () => {
  it("shows Failed with the error count for an all-errored column", () => {
    const { container } = renderHeader({
      id: "c1",
      name: "Groundedness",
      originType: "evaluation",
      status: "Failed",
      metadata: { error_count: 50, cell_count: 50 },
    });
    expect(
      container.querySelector('[data-icon="solar:danger-circle-linear"]'),
    ).toHaveAttribute("aria-label", "Failed: 50 of 50 cells errored");
  });

  it("shows Partially completed with the error count", () => {
    const { container } = renderHeader({
      id: "c2",
      name: "Judge",
      originType: "evaluation",
      status: "PartialCompleted",
      metadata: { error_count: 3, cell_count: 8 },
    });
    expect(
      container.querySelector('[data-icon="solar:danger-triangle-linear"]'),
    ).toHaveAttribute(
      "aria-label",
      "Partially completed: 3 of 8 cells errored",
    );
  });

  it("shows no failure for a completed column", () => {
    renderHeader({
      id: "c3",
      name: "Clean",
      originType: "evaluation",
      status: "Completed",
      metadata: {},
    });
    expect(screen.queryByLabelText(/errored/)).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Failed")).not.toBeInTheDocument();
  });
});
