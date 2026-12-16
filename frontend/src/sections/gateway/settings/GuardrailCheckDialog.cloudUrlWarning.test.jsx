import React from "react";
import { afterEach, describe, it, expect, vi } from "vitest";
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
      placeholder: "Leave empty to use this platform",
      helperText:
        "Leave empty to use this platform. Otherwise only this platform's own API URL or https://api.futureagi.com is accepted.",
    },
  ],
};

describe("GuardrailCheckDialog selfhost cloud Base URL warning", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("opens Base URL empty and shows selfhost-cloud-base-url-warning when cloud URL is typed", () => {
    vi.stubGlobal("location", {
      ...window.location,
      hostname: "gateway.internal.test",
    });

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

    const input = screen.getByPlaceholderText("Leave empty to use this platform");
    expect(input.value).toBe("");
    expect(
      screen.queryByTestId("selfhost-cloud-base-url-warning"),
    ).not.toBeInTheDocument();

    fireEvent.change(input, { target: { value: "https://api.futureagi.com" } });
    const warning = screen.getByTestId("selfhost-cloud-base-url-warning");
    expect(warning).toHaveTextContent(/Future AGI Cloud/i);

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

  it("does not show selfhost warning on Future AGI Cloud origins", () => {
    vi.stubGlobal("location", {
      ...window.location,
      hostname: "app.futureagi.com",
    });

    render(
      <GuardrailCheckDialog
        open
        onClose={vi.fn()}
        onSave={vi.fn()}
        checkName="futureagi-eval"
        initialData={{ enabled: true, action: "block", config: {} }}
        providerMeta={FUTUREAGI_META}
      />,
    );

    const input = screen.getByPlaceholderText("Leave empty to use this platform");
    fireEvent.change(input, { target: { value: "https://api.futureagi.com" } });
    expect(
      screen.queryByTestId("selfhost-cloud-base-url-warning"),
    ).not.toBeInTheDocument();
  });
});
