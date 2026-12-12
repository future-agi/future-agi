// Words (A2): a retry action reads "Try again", never "Retry".
import React from "react";
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import HubSourceGate from "./HubSourceGate";
import { PIN } from "../__tests__/fixtures/hubBundleFixtures";

vi.mock("src/utils/axios", () => ({ default: { get: vi.fn() } }));

describe("Hub source failure", () => {
  it("offers Try again, not Retry", async () => {
    const load = vi
      .fn()
      .mockRejectedValue(
        new Error(
          "The pinned Hub version changed during download. Try again or upload manually.",
        ),
      );
    render(
      <HubSourceGate hubRef={PIN} workspaceId="w1" load={load}>
        {() => null}
      </HubSourceGate>,
    );
    await screen.findByTestId("hub-source-error");
    const button = screen.getByTestId("hub-source-retry");
    expect(button).toHaveTextContent(/^Try again$/);
    expect(document.body.textContent).not.toMatch(/Retry/);
  });
});
