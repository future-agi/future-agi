import React from "react";
import { describe, it, expect, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";

import GuardrailCheckDialog from "./GuardrailCheckDialog";

const FUTUREAGI_META = {
  name: "futureagi-eval",
  label: "Future AGI Eval",
  provider: "futureagi",
  hideConfidence: true,
  fields: [
    {
      key: "base_url",
      label: "Base URL",
      type: "text",
      placeholder: "http://localhost:8000",
      helperText:
        "Leave empty to use this platform. Enter a custom URL only when evaluating against a separate Future AGI API instance.",
    },
  ],
};

describe("OME-1802: GuardrailCheckDialog selfhost cloud Base URL warning", () => {
  it("opens Base URL empty and shows selfhost-cloud-base-url-warning when cloud URL is typed", () => {
    const onSave = vi.fn();
    render(
      <GuardrailCheckDialog
        open
        onClose={vi.fn()}
        onSave={onSave}
        checkName="futureagi-eval"
        initialData={{ enabled: true, action: "block", config: {} }}
        providerMeta={FUTUREAGI_META}
      />,
    );

    const input = screen.getByPlaceholderText("http://localhost:8000");
    expect(input.value).toBe("");
    expect(
      screen.queryByTestId("selfhost-cloud-base-url-warning"),
    ).not.toBeInTheDocument();

    fireEvent.change(input, { target: { value: "https://api.futureagi.com" } });
    const warning = screen.getByTestId("selfhost-cloud-base-url-warning");
    expect(warning).toHaveTextContent(/points to Future AGI Cloud/i);

    fireEvent.change(input, { target: { value: "" } });
    expect(
      screen.queryByTestId("selfhost-cloud-base-url-warning"),
    ).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /^save$/i }));
    expect(onSave).toHaveBeenCalledWith(
      "futureagi-eval",
      expect.not.objectContaining({
        config: expect.objectContaining({ base_url: expect.anything() }),
      }),
    );
  });
});
