import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import {
  UNFINISHED_REASONS,
  unfinishedAriaLabel,
  unfinishedTooltipLines,
  type UnfinishedReasonCode,
  type UnfinishedSummary,
} from "../unfinishedCalls";

vi.mock("src/components/iconify", () => ({
  default: ({ icon }: { icon: string }) => (
    <span data-testid="icon" data-icon={icon} />
  ),
}));

const { default: UnfinishedCallsFlag } = await import("../UnfinishedCallsFlag");

const sample = (
  overrides: Partial<UnfinishedSummary> = {},
): UnfinishedSummary => ({
  count: 1,
  total: 12,
  reasons: [{ reason: "stopped", count: 1 }],
  resumable: true,
  ...overrides,
});

describe("UnfinishedCallsFlag", () => {
  it("renders nothing when unfinished is null, undefined, or has count 0", () => {
    const { container, rerender } = render(
      <UnfinishedCallsFlag unfinished={null} />,
    );
    expect(container.firstChild).toBeNull();

    rerender(<UnfinishedCallsFlag unfinished={undefined} />);
    expect(container.firstChild).toBeNull();

    rerender(
      <UnfinishedCallsFlag
        unfinished={{ count: 0, total: 4, reasons: [], resumable: false }}
      />,
    );
    expect(container.firstChild).toBeNull();
  });

  it("shows the warning icon, count, and up to two reason icons with +N overflow", () => {
    render(
      <UnfinishedCallsFlag
        unfinished={sample({
          count: 5,
          total: 10,
          reasons: [
            { reason: "stopped", count: 2 },
            { reason: "platform_error", count: 1 },
            { reason: "usage_limit", count: 1 },
            { reason: "not_started", count: 1 },
          ],
        })}
      />,
    );

    const icons = screen
      .getAllByTestId("icon")
      .map((el) => el.getAttribute("data-icon"));
    expect(icons).toEqual([
      "solar:danger-triangle-linear",
      "solar:stop-circle-linear",
      "solar:cloud-cross-linear",
    ]);
    expect(screen.getByText("5")).toBeInTheDocument();
    expect(screen.getByText("+2")).toBeInTheDocument();
  });

  it("omits +N when there are two or fewer distinct reasons", () => {
    render(
      <UnfinishedCallsFlag
        unfinished={sample({
          count: 3,
          total: 10,
          reasons: [
            { reason: "timed_out", count: 2 },
            { reason: "could_not_start", count: 1 },
          ],
        })}
      />,
    );

    const icons = screen
      .getAllByTestId("icon")
      .map((el) => el.getAttribute("data-icon"));
    expect(icons).toEqual([
      "solar:danger-triangle-linear",
      "solar:hourglass-linear",
      "solar:plug-circle-linear",
    ]);
    expect(screen.queryByText(/^\+/)).toBeNull();
  });

  it.each(Object.keys(UNFINISHED_REASONS) as UnfinishedReasonCode[])(
    "renders the exact icon, tooltip line, and aria text for reason %s",
    async (reason) => {
      const summary = sample({
        count: 1,
        total: 12,
        reasons: [{ reason, count: 1 }],
        resumable: true,
      });

      render(<UnfinishedCallsFlag unfinished={summary} />);

      const button = screen.getByRole("button", {
        name: unfinishedAriaLabel(summary),
      });
      const icons = screen
        .getAllByTestId("icon")
        .map((el) => el.getAttribute("data-icon"));
      expect(icons).toEqual([
        "solar:danger-triangle-linear",
        UNFINISHED_REASONS[reason].icon,
      ]);

      fireEvent.mouseOver(button);
      expect(
        await screen.findByText(`· 1 ${UNFINISHED_REASONS[reason].phrase}`),
      ).toBeInTheDocument();
      // Tooltip describes the button rather than replacing its accessible label while open.
      expect(button).not.toHaveAttribute("aria-labelledby");
      expect(
        screen.getByRole("button", { name: unfinishedAriaLabel(summary) }),
      ).toBe(button);
    },
  );

  it("handles singular and plural headers and resumable vs non-resumable guidance", () => {
    const singleTotal = sample({
      count: 1,
      total: 1,
      reasons: [{ reason: "stopped", count: 1 }],
      resumable: true,
    });
    expect(unfinishedTooltipLines(singleTotal)).toEqual([
      "1 of 1 call did not finish",
      "· 1 stopped when the run was stopped",
      "Resume them or run again. Click to open the run.",
    ]);

    const oneOfMany = sample({
      count: 1,
      total: 12,
      reasons: [{ reason: "platform_error", count: 1 }],
      resumable: false,
    });
    expect(unfinishedTooltipLines(oneOfMany)).toEqual([
      "1 of 12 calls did not finish",
      "· 1 ended by a platform error",
      "Run them again. Click to open the run.",
    ]);

    const plural = sample({
      count: 3,
      total: 12,
      reasons: [
        { reason: "stopped", count: 2 },
        { reason: "not_started", count: 1 },
      ],
      resumable: true,
    });
    expect(unfinishedTooltipLines(plural)).toEqual([
      "3 of 12 calls did not finish",
      "· 2 stopped when the run was stopped",
      "· 1 never started",
      "Resume them or run again. Click to open the run.",
    ]);
  });

  it("falls back to the other icon and phrase for an unknown reason", () => {
    const summary = sample({
      count: 2,
      total: 6,
      reasons: [{ reason: "future_reason", count: 2 }],
      resumable: false,
    });

    render(<UnfinishedCallsFlag unfinished={summary} />);

    const icons = screen
      .getAllByTestId("icon")
      .map((el) => el.getAttribute("data-icon"));
    expect(icons).toEqual([
      "solar:danger-triangle-linear",
      "solar:question-circle-linear",
    ]);
    expect(
      screen.getByRole("button", {
        name: "2 of 6 calls did not finish. · 2 ended for another reason. Run them again. Click to open the run.",
      }),
    ).toBeInTheDocument();
  });

  it("calls onOpen once and stops propagation to an enclosing row click handler", () => {
    const onRowClick = vi.fn();
    const onOpen = vi.fn();
    const summary = sample();

    render(
      <div onClick={onRowClick}>
        <UnfinishedCallsFlag unfinished={summary} onOpen={onOpen} />
      </div>,
    );

    fireEvent.click(
      screen.getByRole("button", { name: unfinishedAriaLabel(summary) }),
    );

    expect(onOpen).toHaveBeenCalledTimes(1);
    expect(onRowClick).not.toHaveBeenCalled();
  });

  it("shows resumable guidance for completed runs with platform_error unfinished calls", () => {
    const summary = sample({
      count: 1,
      total: 2,
      reasons: [{ reason: "platform_error", count: 1 }],
      resumable: true,
    });

    expect(unfinishedTooltipLines(summary)).toEqual([
      "1 of 2 calls did not finish",
      "· 1 ended by a platform error",
      "Resume them or run again. Click to open the run.",
    ]);
  });
});
