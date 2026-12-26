import React from "react";
import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";

import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import {
  PREFLIGHT_CONNECTOR,
  PROVIDER_TO_CONNECTOR,
} from "src/api/simulate-environments/preflightPayload";
import CallHeadline from "../workspace/runs/detail/CallHeadline";

describe("Simulate runner preflight, chat endpoint, and ALK attribution", () => {
  it("scrubs raw sandbox and callback env var names into product copy", () => {
    const daytonaMsg = errorMessage({
      response: {
        data: {
          error: "sandbox_provider_not_configured",
          message:
            "DAYTONA_API_KEY and either ALK_DAYTONA_SNAPSHOT or ALK_DAYTONA_DOCKERFILE are required",
        },
      },
    });
    expect(daytonaMsg).not.toMatch(/DAYTONA_API_KEY|ALK_DAYTONA_/);
    expect(daytonaMsg).toMatch(/sandbox provider/i);

    const sdkMsg = errorMessage(
      "the Daytona SDK is not installed; rebuild with --build-arg EXTRAS=sandbox",
    );
    expect(sdkMsg).not.toMatch(/EXTRAS=sandbox|Dockerfile/);
    expect(sdkMsg).toMatch(/sandbox runtime package/i);
  });

  it("maps others chat endpoint provider to the http preflight connector", () => {
    expect(PROVIDER_TO_CONNECTOR.others).toBe(
      PREFLIGHT_CONNECTOR.CHAT_ENDPOINT,
    );
    expect(PREFLIGHT_CONNECTOR.CHAT_ENDPOINT).toBe("http");
  });

  it("marks mapped and unknown personas cleanly in CallHeadline", () => {
    const { rerender } = render(
      <CallHeadline
        task={{
          status: "inconclusive",
          sourceScenario: "Banking",
          persona: "Zoltan Verifier",
          personaAttribution: "mapped",
        }}
      />,
    );
    expect(screen.getByText(/Zoltan Verifier \(Mapped\)/)).toBeInTheDocument();

    rerender(
      <CallHeadline
        task={{
          status: "inconclusive",
          sourceScenario: "Banking",
          persona: "",
          personaAttribution: "unknown",
        }}
      />,
    );
    expect(screen.getByText(/Unknown persona/)).toBeInTheDocument();

    rerender(
      <CallHeadline
        task={{
          status: "passed",
          sourceScenario: "Banking",
          persona: "Marie Dubois",
          personaAttribution: "scenario_row",
        }}
      />,
    );
    expect(
      screen.getByText(/Marie Dubois \(From the scenario row\)/),
    ).toBeInTheDocument();
  });
});
