import { describe, expect, it } from "vitest";
import { isAttachmentCall } from "../attachmentCall";
import { spanImage } from "src/components/attachments/__tests__/fixtures";

const callRecording = spanImage(0, {
  reference: {
    modality: "audio",
    mime_type: "audio/ogg",
    purpose: "conversation_recording",
  },
});

const node = (id, fields = {}) => ({
  observation_span: {
    id,
    trace: "trace-1",
    name: id,
    observation_type: "unknown",
    ...fields,
  },
  children: fields.children || [],
});

// The LiveKit shape: agent_session, a child of the conversation root,
// carries the recording.
const livekitTree = (rootFields = {}, sessionFields = {}) => [
  node("job_entrypoint", {
    observation_type: "conversation",
    ...rootFields,
    children: [
      node("agent_session", { attachments: [callRecording], ...sessionFields }),
    ],
  }),
];

describe("isAttachmentCall", () => {
  it("recognises a conversation root with a call recording attached on any span", () => {
    expect(isAttachmentCall(livekitTree())).toBe(true);
    // Pipecat attaches the recording to the conversation root itself.
    const pipecat = [
      node("conversation", {
        observation_type: "CONVERSATION",
        attachments: [callRecording],
      }),
    ];
    expect(isAttachmentCall(pipecat)).toBe(true);
  });

  it("leaves calls with no attached recording to their existing view (Vapi, Retell)", () => {
    expect(isAttachmentCall(livekitTree({}, { attachments: [] }))).toBe(false);
    const legacy = [
      node("call", { observation_type: "conversation", recording_url: "x" }),
    ];
    expect(isAttachmentCall(legacy)).toBe(false);
  });

  it("requires the parentless conversation root Voice Observability reads", () => {
    expect(isAttachmentCall(livekitTree({ observation_type: "agent" }))).toBe(
      false,
    );
    expect(isAttachmentCall(livekitTree({ parent_span_id: "outer" }))).toBe(
      false,
    );
  });

  it("does not count attachments other than an audio call recording", () => {
    const withAttachment = (reference) =>
      livekitTree({}, { attachments: [spanImage(1, { reference })] });

    // An image.
    expect(isAttachmentCall(withAttachment({}))).toBe(false);
    // Audio, but one turn rather than the whole call.
    expect(
      isAttachmentCall(
        withAttachment({
          modality: "audio",
          mime_type: "audio/wav",
          purpose: "turn_recording",
        }),
      ),
    ).toBe(false);
    // A row the attachment contract rejects.
    expect(
      isAttachmentCall(livekitTree({}, { attachments: [{ reference: {} }] })),
    ).toBe(false);
  });

  it("returns false when there is no usable tree", () => {
    expect(isAttachmentCall(undefined)).toBe(false);
    expect(isAttachmentCall([])).toBe(false);
    expect(isAttachmentCall([{}])).toBe(false);
  });
});
