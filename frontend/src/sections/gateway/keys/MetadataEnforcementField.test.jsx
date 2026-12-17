import { describe, expect, it, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import MetadataEnforcementField from "./MetadataEnforcementField";

vi.mock("../custom-properties/hooks/useCustomProperties", () => ({
  useCustomProperties: () => ({
    data: [
      { name: "application", required: true },
      { name: "service", required: true },
      { name: "optional", required: false },
    ],
  }),
}));

describe("MetadataEnforcementField", () => {
  it("shows the required properties and allows a staged rollout", () => {
    const onChange = vi.fn();
    render(<MetadataEnforcementField value="off" onChange={onChange} />);
    expect(
      screen.getByText("Required properties: application, service"),
    ).toBeInTheDocument();
    fireEvent.mouseDown(screen.getByRole("combobox"));
    fireEvent.click(screen.getByRole("option", { name: "Log only" }));
    expect(onChange).toHaveBeenCalledWith("log_only");
  });
});
