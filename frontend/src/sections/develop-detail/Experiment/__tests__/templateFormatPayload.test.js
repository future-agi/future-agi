import { describe, expect, it } from "vitest";
import { promptConfigTransform } from "../utils";

const messages = [{ role: "user", content: [{ type: "text", text: "{{q}}" }] }];

describe("experiment payload template_format", () => {
  it("sends a TTS card's template format with each run", () => {
    const [entry] = promptConfigTransform(
      [
        {
          messages,
          model: [{ value: "tts-1", voices: [{ voice: "alloy" }] }],
          modelParams: {},
          configuration: {
            toolChoice: "auto",
            tools: [],
            template_format: "jinja",
          },
        },
      ],
      "tts",
      "audio",
    );
    // Tools are dropped for media runs; the format is kept.
    expect(entry.configuration).toEqual({ template_format: "jinja" });
  });

  it("sends an Image card's template format with each run", () => {
    const [entry] = promptConfigTransform(
      [
        {
          messages,
          model: [{ value: "gpt-image-1" }],
          modelParams: {},
          configuration: { template_format: "mustache" },
        },
      ],
      "image",
      "image",
    );
    expect(entry.configuration).toEqual({ template_format: "mustache" });
  });

  it("sends no format for a media card without a pick (server default)", () => {
    const [entry] = promptConfigTransform(
      [
        {
          messages,
          model: [{ value: "gpt-image-1" }],
          modelParams: {},
          configuration: { toolChoice: "auto", tools: [] },
        },
      ],
      "image",
      "image",
    );
    expect(entry.configuration).toEqual({});
  });
});
