import { describe, it, expect } from "vitest";
import { screen } from "@testing-library/react";

import { render } from "src/utils/test-utils";
import RuntimePreflight from "../RuntimePreflight";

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
                provider: "OpenAI",
                purpose: "OpenAI key for the agent's LLM",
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
      screen.getByText("OpenAI key for the agent's LLM"),
    ).toBeInTheDocument();
    expect(screen.getByText("Warm cache")).toBeInTheDocument();
    expect(screen.getByText("Missing")).toBeInTheDocument();
    expect(screen.getAllByText("Provided")).toHaveLength(2);
    expect(screen.queryByText("target_provider")).toBeNull();
    expect(screen.queryByText("missing")).toBeNull();
  });

  it("names each missing key and what it is for, without a generic failure", () => {
    render(
      <RuntimePreflight
        status="done"
        result={{
          ready_to_submit: false,
          credentials: {
            scanned_files: 2,
            detected_connectors: [],
            requirements: [
              {
                environment_name: "OPENAI_API_KEY",
                provider: "OpenAI",
                purpose: "OpenAI key for the agent's LLM",
                required: true,
                status: "missing",
                message:
                  "OpenAI key for the agent's LLM is missing. Add it to connect and build.",
              },
              {
                environment_name: "DEEPGRAM_API_KEY",
                provider: "Deepgram",
                purpose: "Deepgram key for speech-to-text",
                required: true,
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
      screen.getByText("Add 1 required key to continue"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "OpenAI key for the agent's LLM is missing. Add it to connect and build.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Deepgram key for speech-to-text"),
    ).toBeInTheDocument();
    expect(screen.queryByText("Credentials need attention")).toBeNull();
  });

  it("says which provider rejected a key on its row", () => {
    render(
      <RuntimePreflight
        status="done"
        result={{
          ready_to_submit: false,
          checks: [
            {
              id: "credentials_valid",
              status: "failed",
              missing: ["OPENAI_API_KEY"],
            },
          ],
          credentials: {
            scanned_files: 1,
            detected_connectors: [],
            requirements: [
              {
                environment_name: "OPENAI_API_KEY",
                purpose: "OpenAI key for the agent's LLM",
                required: true,
                status: "configured",
              },
            ],
            credential_choices: [],
            probe: [
              {
                provider: "openai",
                label: "OpenAI",
                aliases: ["OPENAI_API_KEY"],
                ok: false,
                rejected: true,
                message: "OpenAI rejected OPENAI_API_KEY (HTTP 401)",
              },
            ],
          },
        }}
      />,
    );

    expect(
      screen.getByText("OpenAI rejected this key. Paste a new value."),
    ).toBeInTheDocument();
    expect(screen.getByText("Rejected")).toBeInTheDocument();
    expect(screen.getByText("OpenAI: rejected")).toBeInTheDocument();
    expect(screen.queryByText("Provided")).toBeNull();
  });
});
