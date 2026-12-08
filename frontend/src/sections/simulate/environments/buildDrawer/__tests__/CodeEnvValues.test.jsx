import { describe, it, expect, vi } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import CodeEnvValues from "../forms/CodeEnvValues";

const renderEnv = (props = {}) =>
  render(
    <CodeEnvValues
      names={["LOG_LEVEL", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"]}
      requiredNames={["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]}
      values={{}}
      onValues={vi.fn()}
      extra={[]}
      onExtra={vi.fn()}
      {...props}
    />,
  );

describe("CodeEnvValues", () => {
  it("marks required env values with * instead of a lock icon and sorts required rows first", () => {
    const { container } = renderEnv();

    const rows = screen.getAllByTestId(/^env-row-/);
    expect(rows.map((el) => el.getAttribute("data-testid"))).toEqual([
      "env-row-OPENAI_API_KEY",
      "env-row-ANTHROPIC_API_KEY",
      "env-row-LOG_LEVEL",
    ]);

    expect(
      within(screen.getByTestId("env-row-OPENAI_API_KEY")).getByLabelText(
        "Required",
      ),
    ).toHaveTextContent("*");
    expect(
      within(screen.getByTestId("env-row-ANTHROPIC_API_KEY")).getByLabelText(
        "Required",
      ),
    ).toHaveTextContent("*");
    expect(
      within(screen.getByTestId("env-row-LOG_LEVEL")).queryByLabelText(
        "Required",
      ),
    ).toBeNull();

    // No lock icon; secret inputs remain password-masked.
    expect(
      container.querySelector('[data-icon*="lock"], [icon*="lock"]'),
    ).toBeNull();
    expect(screen.queryByText(/A secret:/)).toBeNull();
    expect(screen.getByTestId("env-value-OPENAI_API_KEY")).toHaveAttribute(
      "type",
      "password",
    );
    expect(screen.getByTestId("env-value-LOG_LEVEL")).toHaveAttribute(
      "type",
      "text",
    );
  });

  it("shows required count when required names are provided and updates as filled", () => {
    const { rerender } = renderEnv({ values: {} });
    expect(screen.getByTestId("env-required-count")).toHaveTextContent(
      "0 of 2 required set",
    );

    rerender(
      <CodeEnvValues
        names={["LOG_LEVEL", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"]}
        requiredNames={["ANTHROPIC_API_KEY", "OPENAI_API_KEY"]}
        values={{ OPENAI_API_KEY: "sk-1", LOG_LEVEL: "debug" }}
        onValues={vi.fn()}
        extra={[]}
        onExtra={vi.fn()}
      />,
    );
    expect(screen.getByTestId("env-required-count")).toHaveTextContent(
      "1 of 2 required set",
    );
  });

  it("includes required names even when absent from names and allows filling them", () => {
    const onValues = vi.fn();
    renderEnv({
      names: ["LOG_LEVEL"],
      requiredNames: ["OPENAI_API_KEY"],
      onValues,
    });

    const input = screen.getByTestId("env-value-OPENAI_API_KEY");
    expect(
      within(screen.getByTestId("env-row-OPENAI_API_KEY")).getByLabelText(
        "Required",
      ),
    ).toBeInTheDocument();
    fireEvent.change(input, { target: { value: "sk-test" } });
    expect(onValues).toHaveBeenCalledWith({ OPENAI_API_KEY: "sk-test" });
  });
});
