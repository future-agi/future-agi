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

  it("shows probe outcomes and human connector names by default", () => {
    render(<PreflightRow build={done([unreachable])} onRun={vi.fn()} />);

    expect(
      within(rowOf("LiveKit")).getByText("Not checked"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("0 source files scanned · Detected: LiveKit"),
    ).toBeInTheDocument();
  });

  it("keeps every failed probe as Failed when probeOutcomes is off", () => {
    render(
      <PreflightRow
        build={done([unreachable])}
        onRun={vi.fn()}
        probeOutcomes={false}
      />,
    );

    expect(
      screen.getByText("Needs attention: 1 of 1 check failed"),
    ).toBeInTheDocument();
    expect(within(rowOf("LiveKit")).getByText("Failed")).toBeInTheDocument();
  });

  it("says Not checked when the provider could not verify the key", () => {
    render(
      <PreflightRow
        build={done([
          {
            provider: "openai",
            label: "OpenAI",
            aliases: ["OPENAI_API_KEY"],
            ok: false,
            unverified: true,
            message: "OpenAI could not verify OPENAI_API_KEY",
          },
        ])}
        onRun={vi.fn()}
      />,
    );

    expect(
      within(rowOf("OpenAI")).getByText("Not checked"),
    ).toBeInTheDocument();
  });

  it("says Failed for a redirect or refused URL", () => {
    render(
      <PreflightRow
        build={done([
          {
            provider: "openai",
            label: "OpenAI",
            aliases: ["OPENAI_BASE_URL"],
            ok: false,
            reason_code: "provider_error",
            message: "OpenAI redirected the check (HTTP 302)",
          },
        ])}
        onRun={vi.fn()}
      />,
    );

    expect(within(rowOf("OpenAI")).getByText("Failed")).toBeInTheDocument();
  });

  it("counts one scanned source file in the singular", () => {
    const build = done([]);
    build.result.credentials.scanned_files = 1;
    render(<PreflightRow build={build} onRun={vi.fn()} />);

    expect(
      screen.getByText("1 source file scanned · Detected: LiveKit"),
    ).toBeInTheDocument();
  });

  it("colours outcomes with the status tokens", () => {
    render(
      <PreflightRow
        build={{
          status: "done",
          readyToSubmit: false,
          error: null,
          result: {
            ready_to_submit: false,
            credentials: {
              scanned_files: 1,
              detected_connectors: [],
              requirements: [
                {
                  environment_name: "OPENAI_API_KEY",
                  purpose: "target_provider",
                  required: true,
                  status: "missing",
                },
              ],
              credential_choices: [],
              probe: [
                {
                  provider: "deepgram",
                  label: "Deepgram",
                  aliases: ["DEEPGRAM_API_KEY"],
                  ok: true,
                  message: "Deepgram accepted DEEPGRAM_API_KEY",
                },
              ],
            },
          },
        }}
        onRun={vi.fn()}
      />,
    );

    expect(getComputedStyle(screen.getByText("Missing")).color).toBe(
      "rgb(180, 83, 9)",
    );
    expect(getComputedStyle(screen.getByText("Verified")).color).toBe(
      "rgb(21, 128, 61)",
    );
  });

  it("keeps the same row node from idle through running to done", () => {
    const idle = { status: "idle", result: null, error: null };
    const { rerender } = render(
      <PreflightRow build={idle} canRun onRun={vi.fn()} />,
    );
    const before = screen.getByTestId("preflight-row");

    rerender(
      <PreflightRow
        build={{ ...idle, status: "running" }}
        canRun
        onRun={vi.fn()}
      />,
    );
    expect(screen.getByTestId("preflight-row")).toBe(before);

    rerender(
      <PreflightRow
        build={{
          status: "done",
          readyToSubmit: true,
          error: null,
          result: {
            ready_to_submit: true,
            credentials: {
              scanned_files: 1,
              detected_connectors: [],
              requirements: [],
              credential_choices: [],
              probe: [],
            },
          },
        }}
        canRun
        onRun={vi.fn()}
      />,
    );
    expect(screen.getByTestId("preflight-row")).toBe(before);
    expect(before.isConnected).toBe(true);
    expect(within(before).getByText("Ready to build")).toBeInTheDocument();
  });
});
