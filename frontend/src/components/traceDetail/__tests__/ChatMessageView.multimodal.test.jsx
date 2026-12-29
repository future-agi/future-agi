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
  "gen_ai.input.messages.0.message.content":
    "What single color is this image?",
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

  it("renders OpenAI, Anthropic, Gemini inlineData, native blob, and image-only messages", () => {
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

    const imgs = screen.getAllByRole("img");
    expect(imgs.map((node) => node.getAttribute("src"))).toEqual([
      "https://cdn.example.com/openai.png",
      DATA_BLUE_PNG,
      DATA_BLUE_PNG,
      DATA_BLUE_PNG,
    ]);
    // Image-only messages must not render the "(empty)" placeholder.
    expect(screen.queryByText("(empty)")).toBeNull();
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
});
