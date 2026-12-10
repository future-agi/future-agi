import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import { PreflightRow } from "../forms/formBits";

const LIVEKIT_ALIASES = [
  "LIVEKIT_URL",
  "LIVEKIT_API_KEY",
  "LIVEKIT_API_SECRET",
];

const done = (probe) => ({
  status: "done",
  readyToSubmit: false,
  error: null,
  result: {
    ready_to_submit: false,
    credentials: {
      scanned_files: 0,
      detected_connectors: ["livekit"],
      requirements: [],
      credential_choices: [],
      probe,
    },
  },
});

const unreachable = {
  provider: "livekit",
  label: "LiveKit",
  aliases: LIVEKIT_ALIASES,
  ok: false,
  retryable: true,
  message: "Couldn't reach LiveKit (ConnectTimeout); try again",
};

const rowOf = (name) => screen.getByText(name).parentElement.parentElement;

describe("PreflightRow probe outcomes", () => {
  it("says LiveKit could not be reached, not that the credentials are wrong", () => {
    render(
      <PreflightRow
        build={done([unreachable])}
        onRun={vi.fn()}
        probeOutcomes
      />,
    );

    expect(
      screen.getByText("Couldn't finish the credential check, try again"),
    ).toBeInTheDocument();
    expect(
      within(rowOf("LiveKit")).getByText("Not checked"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Needs attention/)).toBeNull();
  });

  it("still needs attention when a provider fails the check outright", () => {
    render(
      <PreflightRow
        build={done([
          {
            provider: "livekit",
            label: "LiveKit",
            aliases: LIVEKIT_ALIASES,
            ok: false,
            message: "LiveKit answered HTTP 500",
          },
          {
            ...unreachable,
            provider: "livekit_target",
            label: "LiveKit agent",
          },
        ])}
        onRun={vi.fn()}
        probeOutcomes
      />,
    );

    expect(
      screen.getByText("Needs attention: 2 of 2 checks failed"),
    ).toBeInTheDocument();
    expect(within(rowOf("LiveKit")).getByText("Failed")).toBeInTheDocument();
    expect(
      within(rowOf("LiveKit agent")).getByText("Not checked"),
    ).toBeInTheDocument();
  });

  it("marks a probe the provider rejected", () => {
    render(
      <PreflightRow
        build={done([
          {
            provider: "openai",
            label: "OpenAI",
            aliases: ["OPENAI_API_KEY"],
            ok: false,
            rejected: true,
            message: "OpenAI rejected OPENAI_API_KEY (HTTP 401)",
          },
        ])}
        onRun={vi.fn()}
        probeOutcomes
      />,
    );

    expect(within(rowOf("OpenAI")).getByText("Rejected")).toBeInTheDocument();
  });

  it("names detected connectors through connectorName", () => {
    render(
      <PreflightRow
        build={done([])}
        onRun={vi.fn()}
        connectorName={(id) => (id === "livekit" ? "LiveKit" : id)}
      />,
    );

    expect(
      screen.getByText("0 source files scanned · Detected: LiveKit"),
    ).toBeInTheDocument();
  });

  it("keeps every failed probe as Failed without probeOutcomes", () => {
    render(<PreflightRow build={done([unreachable])} onRun={vi.fn()} />);

    expect(
      screen.getByText("Needs attention: 1 of 1 check failed"),
    ).toBeInTheDocument();
    expect(within(rowOf("LiveKit")).getByText("Failed")).toBeInTheDocument();
    expect(
      screen.getByText("0 source files scanned · Detected: livekit"),
    ).toBeInTheDocument();
  });
});
