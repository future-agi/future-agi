import React, { useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen } from "src/utils/test-utils";

import RoutingConfigTab from "../RoutingConfigTab";
import { lowerTimeoutLimits } from "../modelTimeoutLimits";

vi.mock("../../hooks/useAvailableModels", () => ({
  useAvailableModels: () => ["writer"],
}));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true, disabledReason: null }),
}));

const GATEWAY = {
  gateway: { max_request_timeout_ms: 300_000 },
  providers: {
    own: { models: ["writer"], default_timeout: 60 },
    patient: { models: ["writer"], default_timeout: 600 },
    other: { models: ["reader"], default_timeout: 5 },
  },
};
const OWN =
  "own still stops after 60 s: its own timeout is shorter. Raise it in Providers.";
const MAX = "This gateway stops every request after 5 min.";
const IGNORED = "The gateway ignores this value. Use a time such as 60s or 2m.";

describe("lowerTimeoutLimits", () => {
  it.each([
    ["a timeout under every limit", "writer", "45s", []],
    ["a timeout equal to the provider's", "writer", "60s", []],
    ["a provider's shorter timeout", "writer", "2m", [OWN]],
    ["the gateway's maximum as well", "writer", "15m", [OWN, MAX]],
    ["a model named with its provider", "own/writer", "2m", [OWN]],
    ["another provider's model of that name", "patient/writer", "2m", []],
    ["a value the gateway cannot read", "writer", "60", [IGNORED]],
    ["zero", "writer", "0s", [IGNORED]],
  ])("names %s", (_, model, timeout, expected) => {
    expect(lowerTimeoutLimits(model, timeout, GATEWAY)).toEqual(expected);
  });

  it("guesses no limit while the gateway's config is not read", () => {
    expect(lowerTimeoutLimits("writer", "15m", undefined)).toEqual([]);
    expect(
      lowerTimeoutLimits("writer", "15m", {
        providers: { own: { models: ["writer"] } },
      }),
    ).toEqual([]);
  });
});

describe("Org config > Routing > Model timeouts", () => {
  const onChange = vi.fn();
  // eslint-disable-next-line react/prop-types
  function Tab({ stored = {} }) {
    const [routing, setRouting] = useState({ model_timeouts: stored });
    return (
      <RoutingConfigTab
        routing={routing}
        gatewayConfig={GATEWAY}
        onChange={(next) => {
          onChange(next);
          setRouting(next);
        }}
      />
    );
  }
  const open = async () =>
    userEvent.click(screen.getByRole("button", { name: /^Model timeouts/ }));
  const pickModel = async () => {
    await userEvent.click(screen.getByRole("combobox", { name: "Model" }));
    await userEvent.click(screen.getByRole("option", { name: "writer" }));
  };

  beforeEach(() => onChange.mockReset());

  it("says which limit still ends the call as soon as a longer timeout is added", async () => {
    render(<Tab />);
    await open();
    await pickModel();
    await userEvent.type(screen.getByLabelText("Timeout"), "15m{Enter}");
    expect(onChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ model_timeouts: { writer: "15m" } }),
    );
    expect(screen.getByText(OWN)).toBeVisible();
    expect(screen.getByText(MAX)).toBeVisible();
  });

  it("does not add a time the gateway cannot read", async () => {
    render(<Tab />);
    await open();
    await pickModel();
    const field = screen.getByLabelText("Timeout");
    await userEvent.type(field, "60{Enter}");
    expect(onChange).not.toHaveBeenCalled();
    expect(field).toHaveAccessibleDescription("Use 60s or 2m");
    expect(field).toBeInvalid();
    await userEvent.type(field, "s{Enter}");
    expect(onChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ model_timeouts: { writer: "60s" } }),
    );
  });

  it("marks a stored value that the gateway ignores", async () => {
    render(<Tab stored={{ writer: "soon" }} />);
    await open();
    expect(screen.getByText(IGNORED)).toBeVisible();
  });
});
