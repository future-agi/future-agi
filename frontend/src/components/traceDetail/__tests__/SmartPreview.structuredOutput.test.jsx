import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import SmartPreview from "../SmartPreview";

const prompt = "List the account owners.";
const input = JSON.stringify([{ role: "user", content: prompt }]);
const EmptyCard = () => null;

function preview(output, mode, rawInput = input) {
  return (
    <SmartPreview
      span={{ id: "structured-fixture", observation_type: "LLM" }}
      input={rawInput}
      output={output}
      attributes={{}}
      viewMode={mode}
      ContentCard={EmptyCard}
      AttributesCard={EmptyCard}
      JsonPreviewBlock={EmptyCard}
    />
  );
}

const readFileCall = {
  id: "call-1",
  type: "function",
  function: { name: "read_file", arguments: '{"path":"stats.py"}' },
};

// Records whose fields are not a renderable message stay visible as JSON.
const records = [
  ["records without a role", [{ employee: "x", salary: 1 }], '"salary":1'],
  [
    "role-bearing records without content",
    [
      { name: "Ann", role: "admin" },
      { name: "Bo", role: "viewer" },
    ],
    '"name":"Bo"',
  ],
  [
    "records with object content",
    [{ role: "owner", content: { plan: "pro" } }],
    '"plan":"pro"',
  ],
  [
    "records with an object name",
    [{ role: "owner", content: "Reply", name: { first: "Ann" } }],
    '"first":"Ann"',
  ],
  [
    "records with an object tool call id",
    [{ role: "tool", content: "Reply", tool_call_id: { id: "call-9" } }],
    '"id":"call-9"',
  ],
  [
    "a mixed array with one non-message record",
    [
      { role: "user", content: "Message" },
      { role: "admin", name: "Ann" },
    ],
    '"role":"admin"',
  ],
];
// Role badges or message text that would appear if a record became a message.
const recordTexts = ["admin", "viewer", "owner", "tool", "Reply", "Message"];

// Assistant replies carried outside content, which is null.
const nullContentReplies = [
  [
    "refusal",
    { refusal: "Request declined." },
    '"refusal":"Request declined."',
  ],
  [
    "function_call",
    { function_call: { name: "findOwner", arguments: "{}" } },
    '"name":"findOwner"',
  ],
  ["audio", { audio: { id: "audio-1" } }, '"id":"audio-1"'],
];

// Message metadata the card cannot render is dropped, not displayed.
const invalidMetadata = [
  ["name", { name: { value: "HIDDEN_META" } }],
  ["tool_call_id", { tool_call_id: { value: "HIDDEN_META" } }],
  ["toolCallId", { toolCallId: { value: "HIDDEN_META" } }],
  [
    "tool call name",
    { tool_calls: [{ function: { name: { value: "HIDDEN_META" } } }] },
  ],
];

describe.each(["chat", "markdown"])(
  "unit: SmartPreview %s structured output",
  (mode) => {
    it.each(records)(
      "renders %s as JSON in one reply",
      (_label, output, json) => {
        const { container } = render(preview(JSON.stringify(output), mode));
        expect(screen.getByText(prompt)).toBeVisible();
        expect(screen.getAllByText("assistant")).toHaveLength(1);
        expect(container).toHaveTextContent(json);
        recordTexts.forEach((text) =>
          expect(screen.queryByText(text)).not.toBeInTheDocument(),
        );
      },
    );

    it.each([
      [
        "OpenAI",
        [
          { role: "tool", tool_call_id: "call-1", content: "Tool result" },
          { role: "assistant", content: "Final answer" },
        ],
        ["tool", "call-1", "Tool result", "Final answer"],
      ],
      [
        "Gemini",
        [{ role: "model", parts: [{ text: "Gemini answer" }] }],
        ["model", "Gemini answer"],
      ],
      [
        "native",
        [{ role: "assistant", parts: [{ type: "text", content: "Native" }] }],
        ["assistant", "Native"],
      ],
      [
        "custom role",
        [{ role: "custom-provider-role", content: "Custom answer" }],
        ["custom-provider-role", "Custom answer"],
      ],
    ])("renders a valid %s transcript as chat", (_label, output, texts) => {
      render(preview(JSON.stringify(output), mode));
      expect(screen.getByText(prompt)).toBeVisible();
      texts.forEach((text) => expect(screen.getByText(text)).toBeVisible());
    });

    it.each(nullContentReplies)(
      "renders an output array with a content:null %s reply as chat",
      (_label, reply, json) => {
        const output = [
          { role: "assistant", content: "Owners: Ann and Bo." },
          { role: "assistant", content: null, ...reply },
        ];
        const { container } = render(preview(JSON.stringify(output), mode));
        expect(screen.getByText(prompt)).toBeVisible();
        // One card per message, not one JSON reply holding both.
        expect(screen.getAllByText("assistant")).toHaveLength(2);
        expect(screen.getByText("Owners: Ann and Bo.")).toBeVisible();
        expect(container).toHaveTextContent(json);
      },
    );

    it.each(["array", "object"])(
      "renders tool_calls metadata in a %s output as a tool call card",
      (shape) => {
        const message = {
          role: "assistant",
          content: "Checking the file.",
          tool_calls: [readFileCall],
        };
        const output = shape === "array" ? [message] : message;
        render(preview(JSON.stringify(output), mode));
        expect(screen.getByText("Checking the file.")).toBeVisible();
        const card = screen.getByText("read_file").closest('[role="button"]');
        expect(card).toBeVisible();
        expect(card).toHaveAttribute("aria-expanded", "false");
      },
    );

    it("keeps a tool call from a decoded object argument", () => {
      const message = {
        role: "assistant",
        content: "Checking the file.",
        tool_calls: [{ name: "read_file", arguments: { path: "stats.py" } }],
      };
      const { container } = render(preview([message], mode));
      expect(screen.getByText("read_file")).toBeVisible();
      expect(container).toHaveTextContent('"path": "stats.py"');
    });

    it.each(invalidMetadata)(
      "drops an object-valued %s on input messages without crashing",
      (_label, metadata) => {
        const rawInput = JSON.stringify([
          { role: "user", content: prompt, ...metadata },
        ]);
        let container;
        expect(() => {
          ({ container } = render(preview(undefined, mode, rawInput)));
        }).not.toThrow();
        expect(screen.getByText(prompt)).toBeVisible();
        expect(container).not.toHaveTextContent("HIDDEN_META");
      },
    );

    it.each(invalidMetadata)(
      "drops an object-valued %s on a single output message",
      (_label, metadata) => {
        const output = { role: "assistant", content: "Answer", ...metadata };
        const { container } = render(preview(JSON.stringify(output), mode));
        expect(screen.getByText("Answer")).toBeVisible();
        expect(container).not.toHaveTextContent("HIDDEN_META");
      },
    );
  },
);
