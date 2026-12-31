import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import SmartPreview from "../SmartPreview";
import ChatMessageView from "../ChatMessageView";
import SpanDetailPane from "../SpanDetailPane";

vi.mock("src/components/iconify", () => ({
  default: function IconifyStub() {
    return null;
  },
}));

// Exact 32x32 solid blue PNG and attributes from qa-1229-google-genai Run 5 (TH-16792).
const RAW_BLUE_PNG =
  "iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAIAAAD8GO2jAAAAJklEQVR42u3NsQkAAAjAsP7/tF7hIASyp5pjAoFAIBAIBAKB4EmwOkv8Lom8x/sAAAAASUVORK5CYII=";
const DATA_BLUE_PNG = `data:image/png;base64,${RAW_BLUE_PNG}`;

const GENAI_MULTIMODAL_ATTRIBUTES = {
  "gen_ai.input.messages.0.message.content": "What single color is this image?",
  "gen_ai.input.messages.0.message.role": "user",
  "gen_ai.input.messages.1.message_content.image": RAW_BLUE_PNG,
  "gen_ai.input.messages.1.message_content.type": "image",
  "gen_ai.output.messages.0.message.content":
    "The single color in this image is **blue**.",
  "gen_ai.output.messages.0.message.role": "model",
  "gen_ai.provider.name": "google",
  "gen_ai.request.model": "gemini-2.5-flash",
  "gen_ai.span.kind": "LLM",
};

const GENAI_MULTIMODAL_SPAN = {
  id: "b2d610e862c44789",
  trace: "e5a9b2fd-b22e-4aab-90ce-57a64ceb5830",
  name: "GenerateContent",
  observation_type: "llm",
  model: "gemini-2.5-flash",
  provider: "google",
  status: "OK",
  input: JSON.stringify({
    model: "gemini-2.5-flash",
    contents: ["What single color is this image?", "inline_data=Blob(...)"],
  }),
  output: JSON.stringify({
    candidates: [
      {
        content: {
          parts: [{ text: "The single color in this image is **blue**." }],
          role: "model",
        },
      },
    ],
  }),
  span_attributes: GENAI_MULTIMODAL_ATTRIBUTES,
};

const EmptyCard = () => null;

describe("unit: Span Preview multimodal inline images (TH-16792)", () => {
  it.each(["markdown", "chat"])(
    "renders the inline PNG alongside the user prompt in %s mode",
    (viewMode) => {
      render(
        <SmartPreview
          span={GENAI_MULTIMODAL_SPAN}
          input={GENAI_MULTIMODAL_SPAN.input}
          output={GENAI_MULTIMODAL_SPAN.output}
          attributes={GENAI_MULTIMODAL_ATTRIBUTES}
          viewMode={viewMode}
          ContentCard={EmptyCard}
          AttributesCard={EmptyCard}
          JsonPreviewBlock={EmptyCard}
        />,
      );

      const inlineImages = screen.getByLabelText("Inline message images");
      const userCard = inlineImages.parentElement;
      expect(
        within(userCard).getByText("What single color is this image?"),
      ).toBeVisible();
      expect(within(userCard).queryByText(/iVBORw0KGgo/)).toBeNull();

      const img = within(inlineImages).getByRole("img", {
        name: "Message image 1",
      });
      expect(img).toHaveAttribute("src", DATA_BLUE_PNG);
      expect(img).toHaveAttribute("referrerpolicy", "no-referrer");

      // Clicking the inline thumbnail opens the full-size zoom dialog.
      fireEvent.click(
        within(inlineImages).getByRole("button", {
          name: "Open Message image 1 at full size",
        }),
      );
      const dialog = screen.getByRole("dialog", {
        name: "Message image 1 (full size)",
      });
      expect(within(dialog).getByRole("img")).toHaveAttribute(
        "src",
        DATA_BLUE_PNG,
      );
    },
  );

  it("renders Anthropic, Gemini inlineData, and native blob images inline while gating remote OpenAI image_url behind click-to-load", () => {
    render(
      <ChatMessageView
        input={[
          {
            role: "user",
            content: [
              { type: "text", text: "OpenAI image" },
              {
                type: "image_url",
                image_url: { url: "https://cdn.example.com/openai.png" },
              },
            ],
          },
          {
            role: "user",
            content: [
              {
                type: "image",
                source: {
                  type: "base64",
                  media_type: "image/png",
                  data: RAW_BLUE_PNG,
                },
              },
            ],
          },
          {
            role: "user",
            parts: [
              { text: "Gemini part" },
              { inlineData: { mimeType: "image/png", data: RAW_BLUE_PNG } },
            ],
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
                content: RAW_BLUE_PNG,
              },
            ],
          },
        ]}
      />,
    );

    const initialImgs = screen.getAllByRole("img");
    expect(initialImgs.map((node) => node.getAttribute("src"))).toEqual([
      DATA_BLUE_PNG,
      DATA_BLUE_PNG,
      DATA_BLUE_PNG,
    ]);
    // Image-only messages must not render the "(empty)" placeholder.
    expect(screen.queryByText("(empty)")).toBeNull();

    // Remote URLs must not auto-fetch until the viewer clicks to load them.
    expect(
      screen.getByText("External image (cdn.example.com)"),
    ).toBeVisible();
    const loadButton = screen.getByRole("button", {
      name: "Load image (Message image 1) from cdn.example.com",
    });
    expect(loadButton.parentElement).toHaveAttribute("data-sentry-block", "");
    expect(loadButton.parentElement).toHaveClass("ph-no-capture");

    fireEvent.click(loadButton);

    const loadedImgs = screen.getAllByRole("img");
    expect(loadedImgs.map((node) => node.getAttribute("src"))).toEqual([
      "https://cdn.example.com/openai.png",
      DATA_BLUE_PNG,
      DATA_BLUE_PNG,
      DATA_BLUE_PNG,
    ]);
    expect(loadedImgs[0]).toHaveAttribute("referrerpolicy", "no-referrer");
  });

  it("auto-loads same-origin image_url parts while blocking remote URLs with userinfo stripping, zoom, error fallback, and consent reset", () => {
    const sameOriginUrl = `${window.location.origin}/uploads/same-origin.png`;
    const firstRemoteUrl =
      "https://alice:secret@host-a.example/shared-suffix-1234567890.png";
    const secondRemoteUrl =
      "https://host-b.example/shared-suffix-1234567890.png";
    const sameLengthRemoteUrl =
      "https://host-a.example/shared-suffix-1234567890.png";

    const { container, rerender } = render(
      <ChatMessageView
        input={[
          {
            role: "user",
            content: [{ type: "image_url", image_url: { url: sameOriginUrl } }],
          },
          {
            role: "user",
            content: [
              { type: "image_url", image_url: { url: firstRemoteUrl } },
            ],
          },
        ]}
      />,
    );

    expect(screen.queryByText("(empty)")).toBeNull();
    const [sameOriginImages, remoteImages] = screen.getAllByLabelText(
      "Inline message images",
    );
    expect(within(sameOriginImages).getByRole("img")).toHaveAttribute(
      "src",
      sameOriginUrl,
    );
    expect(within(remoteImages).queryByRole("img")).toBeNull();
    expect(
      within(remoteImages).getByText("External image (host-a.example)"),
    ).toBeVisible();
    expect(container.textContent).not.toContain("alice");
    expect(container.textContent).not.toContain("secret");

    fireEvent.click(
      within(remoteImages).getByRole("button", {
        name: "Load image (Message image 1) from host-a.example",
      }),
    );

    const loadedImg = within(remoteImages).getByRole("img");
    expect(loadedImg).toHaveAttribute("src", sameLengthRemoteUrl);
    expect(loadedImg).toHaveAttribute("referrerpolicy", "no-referrer");

    fireEvent.error(loadedImg);
    expect(within(remoteImages).queryByRole("img")).toBeNull();
    expect(within(remoteImages).getByRole("status")).toHaveTextContent(
      "Unavailable",
    );

    // Rerendering with a same-length, same-suffix remote URL keeps the same
    // React key and must still reset click-to-load consent and zoom state.
    rerender(
      <ChatMessageView
        input={[
          {
            role: "user",
            content: [{ type: "image_url", image_url: { url: sameOriginUrl } }],
          },
          {
            role: "user",
            content: [
              { type: "image_url", image_url: { url: sameLengthRemoteUrl } },
            ],
          },
        ]}
      />,
    );
    const [, afterFirstSwap] = screen.getAllByLabelText(
      "Inline message images",
    );
    fireEvent.click(
      within(afterFirstSwap).getByRole("button", {
        name: "Load image (Message image 1) from host-a.example",
      }),
    );
    expect(within(afterFirstSwap).getByRole("img")).toHaveAttribute(
      "src",
      sameLengthRemoteUrl,
    );
    fireEvent.click(
      within(afterFirstSwap).getByRole("button", {
        name: "Open Message image 1 at full size",
      }),
    );
    const dialog = screen.getByRole("dialog", {
      name: "Message image 1 (full size)",
    });
    expect(within(dialog).getByRole("img")).toHaveAttribute(
      "src",
      sameLengthRemoteUrl,
    );

    rerender(
      <ChatMessageView
        input={[
          {
            role: "user",
            content: [{ type: "image_url", image_url: { url: sameOriginUrl } }],
          },
          {
            role: "user",
            content: [
              { type: "image_url", image_url: { url: secondRemoteUrl } },
            ],
          },
        ]}
      />,
    );
    expect(screen.queryByRole("dialog")).toBeNull();
    const [, afterSecondSwap] = screen.getAllByLabelText(
      "Inline message images",
    );
    expect(within(afterSecondSwap).queryByRole("img")).toBeNull();
    expect(
      within(afterSecondSwap).getByText("External image (host-b.example)"),
    ).toBeVisible();
  });

  it("ignores injected inlineImages, unsafe URLs, fi-attachment refs, and non-image JSON objects", () => {
    const { container } = render(
      <ChatMessageView
        input={[
          {
            role: "user",
            content: [
              { type: "text", text: "Safe prompt" },
              {
                type: "image",
                image: "fi-attachment:5f3f1b6d-d148-4cc6-bce5-1221374ca520",
              },
              { type: "image", image: "relative/broken.png" },
              {
                type: "image",
                image: "data:image/svg+xml;base64,PHN2Zz4=",
              },
            ],
            inlineImages: [`${"javascript"}:alert(1)`, DATA_BLUE_PNG],
          },
        ]}
        output={[
          { name: "Widget", image: "https://cdn.example.com/product.png" },
        ]}
      />,
    );

    expect(screen.getByText("Safe prompt")).toBeVisible();
    expect(container.querySelectorAll("img")).toHaveLength(0);
    expect(container).toHaveTextContent('"name":"Widget"');
  });
});

describe("unit: SpanDetailPane Preview and Attributes image rendering (TH-16792)", () => {
  it("renders normalized data-URI images in both Preview and Attributes with no raw base64 src", () => {
    const { container } = render(
      <SpanDetailPane
        entry={{ observation_span: GENAI_MULTIMODAL_SPAN }}
        projectId="5bd92c69-1649-415c-985f-99100b956d92"
        readOnly
      />,
    );

    const imgs = [...container.querySelectorAll("img")];
    expect(imgs.length).toBeGreaterThanOrEqual(2);
    for (const img of imgs) {
      expect(img.getAttribute("src")).toBe(DATA_BLUE_PNG);
    }
    expect(
      screen.getByRole("img", { name: "Message image 1" }),
    ).toHaveAttribute("src", DATA_BLUE_PNG);
    expect(
      screen.getByRole("img", { name: "Span attribute preview" }),
    ).toHaveAttribute("src", DATA_BLUE_PNG);
  });

  it("falls back to plain text in Attributes instead of rendering a broken <img> for relative or unsafe values", () => {
    const badEntry = {
      observation_span: {
        ...GENAI_MULTIMODAL_SPAN,
        span_attributes: {
          "gen_ai.input.messages.0.message.role": "user",
          "gen_ai.input.messages.0.message.content": "Hello",
          "gen_ai.input.messages.1.message_content.type": "image",
          "gen_ai.input.messages.1.message_content.image":
            "relative/broken-path.png",
          "gen_ai.input.messages.2.message_content.type": "image",
          "gen_ai.input.messages.2.message_content.image":
            "data:image/svg+xml;base64,PHN2Zz4=",
        },
      },
    };

    const { container } = render(
      <SpanDetailPane
        entry={badEntry}
        projectId="5bd92c69-1649-415c-985f-99100b956d92"
        readOnly
      />,
    );

    expect(container.querySelectorAll("img")).toHaveLength(0);
    expect(screen.getByText('"relative/broken-path.png"')).toBeVisible();
    expect(
      screen.getByText('"data:image/svg+xml;base64,PHN2Zz4="'),
    ).toBeVisible();
  });

  it("does not auto-load remote http(s) image URLs in Preview or Attributes until clicked", () => {
    const remoteUrl = "https://tracker.example/pixel.png";
    const remoteEntry = {
      observation_span: {
        ...GENAI_MULTIMODAL_SPAN,
        span_attributes: {
          ...GENAI_MULTIMODAL_ATTRIBUTES,
          "gen_ai.input.messages.1.message_content.image": remoteUrl,
        },
      },
    };

    const { container } = render(
      <SpanDetailPane
        entry={remoteEntry}
        projectId="5bd92c69-1649-415c-985f-99100b956d92"
        readOnly
      />,
    );

    expect(container.querySelectorAll("img")).toHaveLength(0);
    const loadButtons = screen.getAllByRole("button", { name: /load image/i });
    expect(loadButtons.length).toBeGreaterThanOrEqual(2);

    fireEvent.click(loadButtons[0]);
    const imgs = [...container.querySelectorAll("img")];
    expect(imgs).toHaveLength(1);
    expect(imgs[0]).toHaveAttribute("src", remoteUrl);
    expect(imgs[0]).toHaveAttribute("referrerpolicy", "no-referrer");
  });
});
