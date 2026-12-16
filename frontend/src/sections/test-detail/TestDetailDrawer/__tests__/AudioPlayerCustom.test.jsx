import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";

const captured = {
  trackUrls: null,
  multiOnInstance: null,
  singleUrl: null,
  singleReady: null,
};

// The attachment player must never reach the network from these cases.
vi.mock("src/components/attachments/client", () => ({
  resolveAttachments: vi.fn(),
  listAttachments: vi.fn(),
}));

// Mutable so a case can hand back real split channels; hoisted because the
// vi.mock factory below is lifted above this file's other statements.
const { stereo, stereoArgs } = vi.hoisted(() => ({
  stereo: { assistantUrl: "", customerUrl: "", loading: false, error: null },
  stereoArgs: { current: null },
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon, ...props }) => (
    <span data-testid="iconify" data-icon={icon} {...props} />
  ),
}));

vi.mock("src/hooks/use-stereo-channels", () => ({
  default: (...args) => {
    stereoArgs.current = args;
    return stereo;
  },
}));

vi.mock(
  "src/components/multi-track-audio-player/MultiTrackAudioPlayer",
  () => ({
    default: (props) => {
      captured.trackUrls = props.trackUrls;
      captured.multiOnInstance = props.onInstance;
      return <div data-testid="multi-track" />;
    },
    MemoizedBarsIcon: () => <span data-testid="bars" />,
  }),
);

vi.mock("src/components/custom-audio/CustomAudioPlayer", () => ({
  default: (props) => {
    captured.singleUrl = props.audioData?.url;
    captured.singleReady = props.onAudioReady;
    return <div data-testid="single-track" />;
  },
}));

vi.mock(
  "src/components/custom-audio/context-provider/AudioPlaybackContext",
  () => ({
    // eslint-disable-next-line react/prop-types
    AudioPlaybackProvider: ({ children }) => <div>{children}</div>,
  }),
);

// Path is resolved from the component under test, not from this file.
vi.mock("src/sections/test-detail/AudioDownloadButton", () => ({
  default: () => <span data-testid="download" />,
}));

// Imported after the mocks above so the component picks them up.
import AudioPlayerCustom, {
  SingleTrackPlayer,
  StereoMultiTrackPlayer,
} from "../AudioPlayerCustom";

const COMBINED = "https://example.test/recording.wav";

const resetCaptured = () => {
  captured.trackUrls = null;
  captured.multiOnInstance = null;
  captured.singleUrl = null;
  Object.assign(stereo, {
    assistantUrl: "",
    customerUrl: "",
    loading: false,
    error: null,
  });
};

describe("StereoMultiTrackPlayer track selection", () => {
  beforeEach(resetCaptured);

  it.each(["combined", "stereo", "assistant", "customer"])(
    "keeps reserved references out of legacy %s paths",
    (field) => {
      stereoArgs.current = null;
      render(
        <StereoMultiTrackPlayer
          recordings={{
            combined: COMBINED,
            [field]: "fi-attachment:20000000-0000-0000-0000-000000000002",
          }}
        />,
      );

      expect(screen.getByText("Recording unavailable")).toBeInTheDocument();
      // No stereo split, single bar or multi-track player ran.
      expect(stereoArgs.current).toBeNull();
      expect(captured.singleUrl).toBeNull();
      expect(captured.trackUrls).toBeNull();
    },
  );

  it("splits a stereo recording into two channel tracks", () => {
    Object.assign(stereo, {
      assistantUrl: "blob:assistant",
      customerUrl: "blob:customer",
    });

    render(
      <StereoMultiTrackPlayer
        recordings={{ stereo: "https://example.test/stereo.wav" }}
        id="call-0"
      />,
    );

    expect(captured.trackUrls).toHaveLength(2);
    expect(captured.trackUrls.map((t) => t.url)).toEqual([
      "blob:customer",
      "blob:assistant",
    ]);
  });

  it("still splits into customer and assistant rows when channels exist", () => {
    render(
      <StereoMultiTrackPlayer
        recordings={{
          combined: COMBINED,
          assistant: "https://example.test/assistant.wav",
          customer: "https://example.test/customer.wav",
        }}
        id="call-2"
      />,
    );

    expect(captured.trackUrls).toHaveLength(2);
    expect(captured.trackUrls.map((t) => t.name)).toEqual([
      "Customer Audio",
      "Assistant Audio",
    ]);
  });

  it("hands the stereo split the backend's channel layout", () => {
    const layout = { left: "customer", right: "assistant" };
    render(
      <QueryClientProvider client={new QueryClient()}>
        <AudioPlayerCustom
          data={{
            id: "call-3",
            status: "completed",
            provider: "phone",
            call_type: "Inbound",
            recordings: {
              stereo: "https://example.test/stereo.wav",
              stereo_channels: layout,
            },
          }}
        />
      </QueryClientProvider>,
    );

    expect(stereoArgs.current).toEqual([
      "https://example.test/stereo.wav",
      true,
      "phone",
      layout,
    ]);
  });

  it("uses the single-track bar when only a combined mix exists", () => {
    // A two-row waveform can neither be filled nor separate the speakers, and
    // it never reports ready while a track URL is missing.
    render(
      <StereoMultiTrackPlayer
        recordings={{ combined: COMBINED }}
        id="call-1"
      />,
    );

    expect(captured.singleUrl).toBe(COMBINED);
    expect(captured.trackUrls).toBeNull();
  });

  it("reports the recording unavailable when the stereo split fails and nothing else can play", () => {
    // The split is the only source: with it gone both track URLs are empty,
    // and the multi-track player would wait on them forever.
    Object.assign(stereo, { error: "Failed to fetch stereo audio: 403" });
    render(
      <StereoMultiTrackPlayer
        recordings={{ stereo: "https://example.test/stereo.wav" }}
        id="call-1"
      />,
    );

    expect(screen.getByText("Recording unavailable")).toBeInTheDocument();
    expect(captured.trackUrls).toBeNull();
  });

  it("falls back to the mono tracks when the stereo split fails", () => {
    Object.assign(stereo, { error: "Failed to fetch stereo audio: 403" });
    render(
      <StereoMultiTrackPlayer
        recordings={{
          stereo: "https://example.test/stereo.wav",
          assistant: "https://example.test/assistant.wav",
        }}
        id="call-1"
      />,
    );

    expect(screen.queryByText("Recording unavailable")).not.toBeInTheDocument();
    expect(captured.trackUrls.map(({ url }) => url)).toEqual([
      undefined,
      "https://example.test/assistant.wav",
    ]);
  });
});

describe("AudioPlayerCustom picks the renderer from the recording shape", () => {
  beforeEach(resetCaptured);

  it.each([null, {}, { state: "deleted" }, { state: "rejected" }])(
    "never falls back to legacy URLs for an explicit attachment projection %j",
    (recording_attachment) => {
      render(
        <AudioPlayerCustom
          data={{
            module: "project",
            recording_attachment,
            recording_available: true,
            recording: { mono: { combined_url: COMBINED } },
            audio_url: COMBINED,
          }}
        />,
      );

      expect(captured.singleUrl).toBeNull();
      expect(captured.trackUrls).toBeNull();
    },
  );

  it("gives the transcript bridge a synchronized player for a legacy mixed-only recording", () => {
    const onInstance = vi.fn();
    render(
      <StereoMultiTrackPlayer
        recordings={{ combined: COMBINED }}
        onInstance={onInstance}
      />,
    );

    // With a sync callback the one mixed track plays in the multi-track
    // player, which hands its instance to the bridge.
    expect(captured.singleUrl).toBeNull();
    expect(captured.trackUrls.map(({ url }) => url)).toEqual([COMBINED]);
    expect(captured.multiOnInstance).toBe(onInstance);
  });

  it("publishes the single-track bar's instance to a caller that asks for it", () => {
    const onInstance = vi.fn();
    const instance = { getDuration: () => 10 };
    render(<SingleTrackPlayer url={COMBINED} onInstance={onInstance} />);

    // The single bar reports ready with its wavesurfer instance.
    captured.singleReady(instance);
    expect(onInstance).toHaveBeenCalledWith({
      multitrack: instance,
      wavesurfers: [instance],
    });
  });

  it("shows recording unavailable for the project module when the detail has no URLs", () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <AudioPlayerCustom
          data={{ module: "project", recording_available: true }}
        />
      </QueryClientProvider>,
    );

    expect(screen.getByText("Recording unavailable")).toBeInTheDocument();
    expect(
      screen.queryByText("Fetching the recording"),
    ).not.toBeInTheDocument();
    expect(captured.trackUrls).toBeNull();
    expect(captured.singleUrl).toBeNull();
  });

  it.each(["retell", "bland"])(
    "sends a single-URL %s call to the same single-track bar",
    (provider) => {
      render(
        <QueryClientProvider client={new QueryClient()}>
          <AudioPlayerCustom
            data={{
              module: "project",
              recording_available: true,
              call_metadata: { provider },
              recording: { mono: { combined_url: COMBINED } },
            }}
          />
        </QueryClientProvider>,
      );

      expect(captured.singleUrl).toBe(COMBINED);
      expect(captured.trackUrls).toBeNull();
    },
  );

  it("routes a call that names no provider anywhere", () => {
    // The observability detail payload carries `call_metadata: {}` and no
    // top-level provider, so the recording shape is the only signal available.
    render(
      <QueryClientProvider client={new QueryClient()}>
        <AudioPlayerCustom
          data={{
            module: "project",
            recording_available: true,
            call_metadata: {},
            recording: { mono: { combined_url: COMBINED } },
          }}
        />
      </QueryClientProvider>,
    );

    expect(captured.singleUrl).toBe(COMBINED);
    expect(captured.trackUrls).toBeNull();
  });

  it("uses audio_url when an older detail response has no recordings map", () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <AudioPlayerCustom
          data={{
            module: "simulate",
            status: "completed",
            simulation_call_type: "voice",
            audio_url: COMBINED,
            recordings: {},
          }}
        />
      </QueryClientProvider>,
    );

    expect(captured.singleUrl).toBe(COMBINED);
    expect(captured.trackUrls).toBeNull();
  });
});
