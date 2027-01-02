import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import ChatMessageView from "../ChatMessageView";
import SmartPreview from "../SmartPreview";
import SpanDetailPane, { ContentCard } from "../SpanDetailPane";
import MediaReference, { MediaReferenceList } from "../MediaReference";
import CustomDataPointCard from "src/components/traceDetailDrawer/DrawerRightRenderer/CustomDataPointCard";
import IPOPCell from "src/sections/projects/LLMTracing/Renderers/IPOPCell";
import { REPLAY_BLOCK_ATTRIBUTE } from "src/utils/replay-block";
import { REPLAY_BLOCK_CLASS } from "src/utils/sessionReplayPolicy";
import {
  extractMediaRefs,
  extractPartMediaRef,
  formatMediaRefsForSummary,
  splitMediaRefSegments,
} from "../mediaRefUtils";

const getMock = vi.hoisted(() => vi.fn());
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: getMock } };
});
vi.mock("src/components/iconify", () => ({
  default: function IconifyStub() {
    return null;
  },
}));

const IMG_ID = "11111111-2222-4333-8444-555555555555";
const AUD_ID = "66666666-7777-4888-8999-aaaaaaaaaaaa";
const VID_ID = "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff";
const DUMMY_PROJECT_ID = "00000000-0000-4000-8000-000000000001";
const IMG_TOKEN = `@@@fi-media:${IMG_ID}:image/png:11638@@@`;
const AUD_TOKEN = `@@@fi-media:${AUD_ID}:audio/wav:32044@@@`;
const VID_TOKEN = `@@@fi-media:${VID_ID}:video/mp4:96000@@@`;

afterEach(() => {
  vi.useRealTimers();
});

beforeEach(() => {
  getMock.mockReset();
  getMock.mockImplementation(async (url) => {
    if (url.includes(IMG_ID)) {
      return {
        data: {
          status: true,
          result: {
            url: "https://storage.example/signed-image.png",
            mime_type: "image/png",
            size_bytes: 11638,
            expires_in: 300,
          },
        },
      };
    }
    if (url.includes(AUD_ID)) {
      return {
        data: {
          status: true,
          result: {
            url: "https://storage.example/signed-audio.wav",
            mime_type: "audio/wav",
            size_bytes: 32044,
            expires_in: 300,
          },
        },
      };
    }
    if (url.includes(VID_ID)) {
      return {
        data: {
          status: true,
          result: {
            url: "https://storage.example/signed-video.mp4",
            mime_type: "video/mp4",
            size_bytes: 96000,
            expires_in: 300,
          },
        },
      };
    }
    throw new Error(`unexpected media request: ${url}`);
  });
});

describe("unit: mediaRefUtils", () => {
  it("extracts offloaded tokens from OpenAI, OpenInference, Anthropic, Gemini, and native OTel parts", () => {
    expect(
      extractPartMediaRef({
        type: "image_url",
        image_url: { url: IMG_TOKEN },
      }),
    ).toBe(IMG_TOKEN);
    expect(
      extractPartMediaRef({
        type: "image",
        "image.image.url": IMG_TOKEN,
      }),
    ).toBe(IMG_TOKEN);
    expect(
      extractPartMediaRef({
        type: "input_audio",
        input_audio: { data: AUD_TOKEN, format: "wav" },
      }),
    ).toBe(AUD_TOKEN);
    expect(
      extractPartMediaRef({
        type: "image",
        source: { type: "base64", media_type: "image/png", data: IMG_TOKEN },
      }),
    ).toBe(IMG_TOKEN);
    expect(
      extractPartMediaRef({
        inlineData: { mimeType: "audio/wav", data: AUD_TOKEN },
      }),
    ).toBe(AUD_TOKEN);
    expect(
      extractPartMediaRef({
        type: "blob",
        modality: "video",
        mime_type: "video/mp4",
        content: VID_TOKEN,
      }),
    ).toBe(VID_TOKEN);
  });

  it("ignores non-media objects, plain URLs, and telemetry getters", () => {
    const throwingPart = Object.defineProperty({ type: "image" }, "image", {
      enumerable: true,
      get() {
        throw new Error("getter must not run");
      },
    });
    for (const part of [
      null,
      "plain",
      { type: "text", text: IMG_TOKEN },
      { name: "Widget", url: IMG_TOKEN },
      { type: "image", image: "https://cdn.example/pic.png" },
      throwingPart,
    ]) {
      expect(extractPartMediaRef(part)).toBe("");
    }
  });

  it("splits markdown image wrappers and prose without breaking fenced or inline code", () => {
    const md = [
      `Look at ![Chart](${IMG_TOKEN} "Quarterly chart") next.`,
      `Inline \`${AUD_TOKEN}\` stays in code.`,
      "> ```json",
      `> {"clip": "${AUD_TOKEN}"}`,
      "> ```",
      `Trailing ${VID_TOKEN}`,
    ].join("\n");
    const segments = splitMediaRefSegments(md);
    expect(segments.map((s) => s.type)).toEqual([
      "text",
      "media",
      "text",
      "fenced",
      "text",
      "media",
    ]);
    expect(segments[1].token).toBe(IMG_TOKEN);
    expect(segments[2].tokens).toEqual([AUD_TOKEN]);
    expect(segments[3].tokens).toEqual([AUD_TOKEN]);
    expect(segments[5].token).toBe(VID_TOKEN);
    // Unquoted fence is not closed by a quoted fence line, and stray backticks stop at blank lines.
    const edgeMd = [
      "```md",
      "> ```",
      `inside ${IMG_TOKEN}`,
      "```",
      "",
      "Stray ` tick in first paragraph.",
      "",
      `${VID_TOKEN}`,
      "",
      "Stray ` tick in third paragraph.",
    ].join("\n");
    const edgeSegments = splitMediaRefSegments(edgeMd);
    expect(edgeSegments[0].type).toBe("fenced");
    expect(edgeSegments[0].tokens).toEqual([IMG_TOKEN]);
    expect(
      edgeSegments.some((s) => s.type === "media" && s.token === VID_TOKEN),
    ).toBe(true);
    expect(extractMediaRefs(`${IMG_TOKEN} and ${IMG_TOKEN}`)).toEqual([
      IMG_TOKEN,
    ]);
    expect(
      formatMediaRefsForSummary(
        `Img ${IMG_TOKEN}, Aud ${AUD_TOKEN}, Vid ${VID_TOKEN}`,
      ),
    ).toBe("Img [Image], Aud [Audio], Vid [Video]");
  });
});

describe("unit: IPOPCell summarizes offloaded media tokens cleanly", () => {
  it("shows readable labels instead of raw @@@fi-media tokens in grid cells", () => {
    const { container, rerender } = render(<IPOPCell value={AUD_TOKEN} />);
    expect(container.querySelector(".ipop-cell").textContent).toBe("[Audio]");

    rerender(
      <IPOPCell
        value={JSON.stringify({ prompt: "check", image: IMG_TOKEN })}
      />,
    );
    expect(container.querySelector(".ipop-cell").textContent).toBe(
      '{"prompt":"check","image":"[Image]"}',
    );
  });
});

describe("unit: MediaReference privacy, resilience, and batch limits", () => {
  it("marks signed img, audio, and video elements as session-replay blocked", async () => {
    render(
      <>
        <MediaReference token={IMG_TOKEN} />
        <MediaReference token={AUD_TOKEN} />
        <MediaReference token={VID_TOKEN} />
      </>,
    );
    const img = await screen.findByRole("img", {
      name: "Image in this message",
    });
    const audio = await screen.findByLabelText("Audio in this message");
    const video = await screen.findByLabelText("Video in this message");

    for (const el of [img, audio, video]) {
      expect(el).toHaveAttribute(REPLAY_BLOCK_ATTRIBUTE);
      expect(el).toHaveClass(REPLAY_BLOCK_CLASS);
    }
    expect(img).toHaveAttribute("referrerpolicy", "no-referrer");

    fireEvent.error(img);
    expect(screen.getByText("Media unavailable")).toBeVisible();
  });

  it("keeps playing audio mounted when a background URL refresh fails", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let calls = 0;
    getMock.mockImplementation(async () => {
      calls += 1;
      if (calls === 1) {
        return {
          data: {
            status: true,
            result: {
              url: "https://storage.example/signed-audio-1.wav",
              expires_in: 4,
            },
          },
        };
      }
      throw new Error("temporary refresh failure");
    });

    render(<MediaReference token={AUD_TOKEN} />);
    const audio = await screen.findByLabelText("Audio in this message");
    expect(audio).toHaveAttribute(
      "src",
      "https://storage.example/signed-audio-1.wav",
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(3500);
    });
    expect(calls).toBeGreaterThanOrEqual(2);
    expect(screen.getByLabelText("Audio in this message")).toBe(audio);
    expect(screen.queryByText("Media unavailable")).toBeNull();
  });

  it("caps initial media requests and expands on demand", async () => {
    getMock.mockImplementation(async (url) => ({
      data: {
        status: true,
        result: {
          url: `https://storage.example/${url}`,
          expires_in: 300,
        },
      },
    }));
    const tokens = Array.from({ length: 25 }, (_, i) => {
      const suffix = String(i + 1).padStart(12, "0");
      return `@@@fi-media:00000000-0000-4000-8000-${suffix}:image/png:1024@@@`;
    });

    render(<MediaReferenceList tokens={tokens} />);
    await waitFor(() => {
      expect(
        screen.getAllByRole("img", { name: "Image in this message" }),
      ).toHaveLength(20);
    });
    expect(getMock).toHaveBeenCalledTimes(20);

    fireEvent.click(
      screen.getByRole("button", { name: "Show 5 more media items" }),
    );
    await waitFor(() => {
      expect(
        screen.getAllByRole("img", { name: "Image in this message" }),
      ).toHaveLength(25);
    });
    expect(getMock).toHaveBeenCalledTimes(25);
  });
});

describe("unit: SpanDetailPane wires MediaReference for Attributes and ContentCard", () => {
  it("renders offloaded PNG, WAV, and MP4 tokens in Attributes instead of broken ImageCard/AudioCellRenderer", async () => {
    const span = {
      id: "span-media-1",
      trace: "trace-media-1",
      name: "MultimodalCall",
      observation_type: "llm",
      model: "gpt-4o",
      provider: "openai",
      status: "OK",
      input: JSON.stringify([
        {
          role: "user",
          content: [
            { type: "text", text: "Describe this picture and audio." },
            { type: "image_url", image_url: { url: IMG_TOKEN } },
            {
              type: "input_audio",
              input_audio: { data: AUD_TOKEN, format: "wav" },
            },
          ],
        },
      ]),
      output: JSON.stringify([
        { role: "assistant", content: "It shows a chart and a voice clip." },
      ]),
      span_attributes: {
        "llm.input_messages.0.message.role": "user",
        "llm.input_messages.0.message.contents.0.message_content.type": "text",
        "llm.input_messages.0.message.contents.0.message_content.text":
          "Describe this picture and audio.",
        "llm.input_messages.0.message.contents.1.message_content.type": "image",
        "llm.input_messages.0.message.contents.1.message_content.image.url":
          IMG_TOKEN,
        "llm.input_messages.0.message.contents.2.message_content.type": "audio",
        "llm.input_messages.0.message.contents.2.message_content.audio":
          AUD_TOKEN,
        "custom.video_preview": VID_TOKEN,
        "custom.summary_with_token": `Uploaded ${IMG_TOKEN} for inspection`,
      },
    };

    const { container } = render(
      <SpanDetailPane
        entry={{ observation_span: span }}
        projectId={DUMMY_PROJECT_ID}
        onClose={() => {}}
        readOnly
      />,
    );

    const imgs = await screen.findAllByRole("img", {
      name: "Image in this message",
    });
    expect(imgs.length).toBeGreaterThanOrEqual(2);
    for (const img of imgs) {
      expect(img).toHaveAttribute(
        "src",
        "https://storage.example/signed-image.png",
      );
    }

    const audios = await screen.findAllByLabelText("Audio in this message");
    expect(audios.length).toBeGreaterThanOrEqual(2);
    for (const audio of audios) {
      expect(audio).toHaveAttribute(
        "src",
        "https://storage.example/signed-audio.wav",
      );
    }

    const video = await screen.findByLabelText("Video in this message");
    expect(video).toHaveAttribute(
      "src",
      "https://storage.example/signed-video.mp4",
    );

    // No raw @@@fi-media token text and no broken <img> pointing at a raw token.
    expect(container.textContent).not.toContain("@@@fi-media:");
    const rawTokenImgs = [...container.querySelectorAll("img")].filter((el) =>
      (el.getAttribute("src") || "").includes("@@@fi-media:"),
    );
    expect(rawTokenImgs).toHaveLength(0);
  });

  it("renders resolved media in ContentCard Markdown mode while keeping Raw mode intact", async () => {
    const payload = JSON.stringify({ prompt: "Check", image: IMG_TOKEN });
    render(<ContentCard title="Input" content={payload} viewMode="markdown" />);

    const img = await screen.findByRole("img", {
      name: "Image in this message",
    });
    expect(img).toHaveAttribute(
      "src",
      "https://storage.example/signed-image.png",
    );

    fireEvent.click(screen.getByText("Raw"));
    expect(
      screen.queryByRole("img", { name: "Image in this message" }),
    ).toBeNull();
  });

  it("formats media tokens in truncated ContentCard Markdown previews while keeping Raw untouched", () => {
    const huge = `${IMG_TOKEN} ${"a".repeat(250)}`;
    const { container } = render(
      <ContentCard
        title="Input"
        content={huge}
        viewMode="markdown"
        previewLimit={100}
      />,
    );
    expect(container.textContent).toContain("[Image]");
    expect(container.textContent).not.toContain("@@@fi-media:");

    fireEvent.click(screen.getByText("Raw"));
    expect(container.textContent).toContain("@@@fi-media:");
  });
});

describe("unit: ChatMessageView and SmartPreview resolve offloaded media", () => {
  it("renders markdown image wrappers, prose tokens, native blobs, and fenced JSON without breaking code blocks", async () => {
    const { container } = render(
      <ChatMessageView
        input={[
          {
            role: "user",
            content: `Here is ![Preview](${IMG_TOKEN})\n\n\`\`\`json\n{"clip":"${AUD_TOKEN}"}\n\`\`\``,
            mediaTokens: [VID_TOKEN],
          },
        ]}
        output={[
          {
            role: "assistant",
            parts: [
              {
                type: "blob",
                modality: "image",
                mime_type: "image/png",
                content: IMG_TOKEN,
              },
            ],
          },
        ]}
      />,
    );

    const imgs = await screen.findAllByRole("img", {
      name: "Image in this message",
    });
    expect(imgs).toHaveLength(2);
    const audio = await screen.findByLabelText("Audio in this message");
    expect(audio).toHaveAttribute(
      "src",
      "https://storage.example/signed-audio.wav",
    );
    // Injected mediaTokens on untrusted telemetry must be ignored.
    expect(screen.queryByLabelText("Video in this message")).toBeNull();
    // Fenced code block remains intact.
    expect(container.querySelector("pre code")?.textContent).toContain(
      '"clip":',
    );
    // Image-only assistant message does not show "(empty)".
    expect(screen.queryByText("(empty)")).toBeNull();
  });

  it("preserves interleaved text/media part order and intact JSON tool messages", async () => {
    const { container } = render(
      <ChatMessageView
        input={[
          {
            role: "user",
            content: [
              { type: "text", text: "First caption" },
              { type: "image_url", image_url: { url: IMG_TOKEN } },
              { type: "text", text: "Second caption" },
              {
                type: "input_audio",
                input_audio: { data: AUD_TOKEN, format: "wav" },
              },
            ],
          },
          {
            role: "tool",
            content: `{"id":1234567890123456789,"status":"ok","screenshot":"${VID_TOKEN}"}`,
          },
        ]}
      />,
    );

    const first = screen.getByText("First caption");
    const img = await screen.findByRole("img", {
      name: "Image in this message",
    });
    const second = screen.getByText("Second caption");
    const audio = await screen.findByLabelText("Audio in this message");
    const video = await screen.findByLabelText("Video in this message");

    expect(
      Boolean(
        first.compareDocumentPosition(img) & Node.DOCUMENT_POSITION_FOLLOWING,
      ),
    ).toBe(true);
    expect(
      Boolean(
        img.compareDocumentPosition(second) & Node.DOCUMENT_POSITION_FOLLOWING,
      ),
    ).toBe(true);
    expect(
      Boolean(
        second.compareDocumentPosition(audio) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ),
    ).toBe(true);
    expect(video).toHaveAttribute(
      "src",
      "https://storage.example/signed-video.mp4",
    );
    const toolPre = container.querySelector("pre code");
    expect(toolPre?.textContent).toContain("1234567890123456789");
    expect(toolPre?.textContent).toContain('"[Video]"');
    expect(toolPre?.textContent).not.toContain("@@@fi-media:");
  });

  it("shows a Show more button when a single text block repeats the same token over the limit", async () => {
    const repeated = Array.from({ length: 25 }, () => IMG_TOKEN).join("\n");
    render(
      <ChatMessageView
        input={[
          {
            role: "user",
            content: [
              { type: "text", text: "Repeated set" },
              { type: "text", text: repeated },
            ],
          },
        ]}
      />,
    );

    await waitFor(() => {
      expect(
        screen.getAllByRole("img", { name: "Image in this message" }),
      ).toHaveLength(20);
    });
    fireEvent.click(
      screen.getByRole("button", { name: "Show 5 more media items" }),
    );
    await waitFor(() => {
      expect(
        screen.getAllByRole("img", { name: "Image in this message" }),
      ).toHaveLength(25);
    });
  });

  it("keeps Responses API offloaded media visible in non-LLM SmartPreview cards", async () => {
    render(
      <SmartPreview
        span={{ id: "agent-1", observation_type: "tool", name: "vision" }}
        input={JSON.stringify([
          {
            role: "user",
            content: [
              { type: "input_text", text: "Scan image" },
              { type: "input_image", image_url: IMG_TOKEN },
            ],
          },
        ])}
        output={AUD_TOKEN}
        attributes={{}}
        viewMode="markdown"
        ContentCard={ContentCard}
        AttributesCard={() => null}
        JsonPreviewBlock={() => null}
      />,
    );

    expect(
      await screen.findByRole("img", { name: "Image in this message" }),
    ).toHaveAttribute("src", "https://storage.example/signed-image.png");
    expect(
      await screen.findByLabelText("Audio in this message"),
    ).toHaveAttribute("src", "https://storage.example/signed-audio.wav");
  });
});

describe("unit: CustomDataPointCard resolves offloaded media tokens", () => {
  it("renders MediaReference instead of broken ImageCard/Audio/Video players", async () => {
    const { container } = render(
      <CustomDataPointCard
        label="Input"
        value={{
          cellValue: [
            { type: "text", text: "Inspect these attachments" },
            { type: "image", image: IMG_TOKEN },
            { type: "audio", audio: AUD_TOKEN },
            { type: "video", video: VID_TOKEN },
          ],
        }}
      />,
    );

    expect(
      await screen.findByRole("img", { name: "Image in this message" }),
    ).toHaveAttribute("src", "https://storage.example/signed-image.png");
    expect(
      await screen.findByLabelText("Audio in this message"),
    ).toHaveAttribute("src", "https://storage.example/signed-audio.wav");
    expect(
      await screen.findByLabelText("Video in this message"),
    ).toHaveAttribute("src", "https://storage.example/signed-video.mp4");
    const badImgs = [...container.querySelectorAll("img")].filter((el) =>
      (el.getAttribute("src") || "").includes("@@@fi-media:"),
    );
    expect(badImgs).toHaveLength(0);
    expect(within(container).queryByText(/@@@fi-media:/)).toBeNull();
  });

  it("preserves CustomJsonViewer alongside resolved media for JSON strings in Markdown tab", async () => {
    const { container } = render(
      <CustomDataPointCard
        label="Tool Output"
        value={{
          cellValue: JSON.stringify({ ok: true, preview: IMG_TOKEN }),
        }}
      />,
    );

    fireEvent.click(screen.getByRole("tab", { name: "Markdown" }));
    expect(
      await screen.findByRole("img", { name: "Image in this message" }),
    ).toHaveAttribute("src", "https://storage.example/signed-image.png");
    expect(container.textContent).toContain("preview");
    expect(container.textContent).toContain("[Image]");
    expect(container.textContent).not.toContain("@@@fi-media:");
  });
});
