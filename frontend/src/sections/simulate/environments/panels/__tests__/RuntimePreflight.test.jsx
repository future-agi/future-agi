import { describe, it, expect, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";

import { render } from "src/utils/test-utils";
import RuntimePreflight from "../RuntimePreflight";
import { PREFLIGHT_FIELD } from "../preflightChecks";

const LIVEKIT_ALIASES = [
  "LIVEKIT_URL",
  "LIVEKIT_API_KEY",
  "LIVEKIT_API_SECRET",
];

function preflight(probe) {
  return {
    ready_to_submit: false,
    credentials: {
      scanned_files: 0,
      requirements: [],
      credential_choices: [],
      probe,
    },
  };
}

describe("RuntimePreflight", () => {
  it("says LiveKit could not be reached, not that the credentials are wrong", () => {
    render(
      <RuntimePreflight
        status="done"
        result={preflight([
          {
            provider: "livekit",
            label: "LiveKit",
            aliases: LIVEKIT_ALIASES,
            ok: false,
            retryable: true,
            message: "Couldn't reach LiveKit (ConnectTimeout); try again",
          },
        ])}
      />,
    );

    expect(
      screen.getByText("Couldn't finish the credential check, try again"),
    ).toBeInTheDocument();
    expect(screen.getByText("LiveKit: not checked")).toBeInTheDocument();
    expect(screen.queryByText("Credentials need attention")).toBeNull();
  });

  it("still says the credentials need attention when a provider rejects them", () => {
    render(
      <RuntimePreflight
        status="done"
        result={preflight([
          {
            provider: "livekit",
            label: "LiveKit",
            aliases: LIVEKIT_ALIASES,
            ok: false,
            message:
              "LiveKit rejected LIVEKIT_URL + LIVEKIT_API_KEY + LIVEKIT_API_SECRET (HTTP 401)",
          },
          {
            provider: "livekit_target",
            label: "LiveKit agent",
            aliases: LIVEKIT_ALIASES,
            ok: false,
            retryable: true,
            message: "Couldn't reach LiveKit (ConnectionError); try again",
          },
        ])}
      />,
    );

    expect(screen.getByText("Credentials need attention")).toBeInTheDocument();
    expect(screen.getByText("LiveKit: failed")).toBeInTheDocument();
    expect(screen.getByText("LiveKit agent: not checked")).toBeInTheDocument();
  });

  it("names a check the server failed when the credentials are fine", () => {
    render(
      <RuntimePreflight
        status="done"
        result={{
          ...preflight([
            {
              provider: "openai",
              label: "OpenAI",
              aliases: ["OPENAI_API_KEY"],
              ok: true,
              message: "OpenAI accepted the key",
            },
          ]),
          checks: [
            {
              id: "packaging",
              label: "Source is buildable",
              status: "failed",
              detail: "No start command found",
              fix: "Add a start command, then run preflight again",
            },
          ],
        }}
      />,
    );

    expect(
      screen.getByText("Needs attention: Source is buildable"),
    ).toBeInTheDocument();
    expect(screen.getByText("Source is buildable: failed")).toBeInTheDocument();
    expect(
      screen.getByText("Add a start command, then run preflight again"),
    ).toBeInTheDocument();
    expect(screen.queryByText("Credentials need attention")).toBeNull();
  });

  it("takes the user to the key the provider rejected", () => {
    Element.prototype.scrollIntoView = vi.fn();
    const message = "Vapi rejected VAPI_API_KEY (HTTP 401)";
    render(
      <>
        <input id={PREFLIGHT_FIELD.key} aria-label="Vapi API key" />
        <RuntimePreflight
          status="done"
          result={{
            ...preflight([
              {
                provider: "vapi",
                label: "Vapi",
                aliases: ["VAPI_API_KEY"],
                ok: false,
                message,
              },
            ]),
            checks: [
              {
                id: "credentials_valid",
                label: "Credentials accepted by provider",
                status: "failed",
                detail: message,
                missing: ["VAPI_API_KEY"],
                fix: "Replace VAPI_API_KEY with a value the provider accepts",
              },
            ],
          }}
        />
      </>,
    );

    fireEvent.click(
      screen.getByRole("button", { name: "Credentials need attention" }),
    );
    expect(screen.getByLabelText("Vapi API key")).toHaveFocus();
    expect(screen.getByRole("button", { name: "Vapi: failed" })).toBeVisible();
  });

  it("names purposes, statuses and connectors in plain words", () => {
    render(
      <RuntimePreflight
        status="done"
        result={{
          ready_to_submit: false,
          credentials: {
            scanned_files: 4,
            detected_connectors: ["livekit", "some_new_thing"],
            requirements: [
              {
                environment_name: "LIVEKIT_API_KEY",
                purpose: "target_provider",
                required: true,
                status: "missing",
              },
              {
                environment_name: "OPENAI_API_KEY",
                purpose: "API key the agent's code reads",
                required: true,
                status: "configured",
              },
              {
                environment_name: "EXTRA_KEY",
                purpose: "warm_cache",
                required: false,
                status: "configured",
              },
            ],
            credential_choices: [],
            probe: [],
          },
        }}
      />,
    );

    expect(
      screen.getByText(
        "4 code files scanned · Detected: LiveKit, Some new thing",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Key for the agent's provider"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("API key the agent's code reads"),
    ).toBeInTheDocument();
    expect(screen.getByText("Warm cache")).toBeInTheDocument();
    expect(screen.getByText("Missing")).toBeInTheDocument();
    expect(screen.getAllByText("Provided")).toHaveLength(2);
    expect(screen.queryByText("target_provider")).toBeNull();
    expect(screen.queryByText("missing")).toBeNull();
  });
});
