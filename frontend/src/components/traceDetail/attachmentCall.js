import { readSpanAttachments } from "../attachments/attachmentPlacement";

// Upper bound on spans visited, so a render never walks an unbounded tree.
const MAX_SPANS = 5000;

// Only an audio attachment recorded as the whole conversation counts.
const isCallRecording = (item) =>
  item.reference.modality === "audio" &&
  item.reference.purpose === "conversation_recording";

// A top-level span (no parent) typed as a conversation: the root Voice
// Observability reads a call from.
const isConversationRoot = (entry) => {
  const span = entry?.observation_span;
  if (!span || span.parent_span_id) return false;
  return String(span.observation_type || "").toLowerCase() === "conversation";
};

/**
 * Whether a trace is a call whose recording arrived as an attachment
 * (LiveKit, Pipecat). That needs a parentless conversation root and an
 * authorized audio conversation recording on some span of the tree. Calls
 * that carry no such attachment (Vapi, Retell) return false, so they keep
 * the Voice Observability view they already have.
 */
export function isAttachmentCall(tree) {
  if (!Array.isArray(tree) || !tree.some(isConversationRoot)) return false;
  const pending = [...tree];
  let visited = 0;
  while (pending.length && visited < MAX_SPANS) {
    visited += 1;
    const entry = pending.pop();
    const items = readSpanAttachments(entry?.observation_span);
    if (items.some(isCallRecording)) return true;
    if (Array.isArray(entry?.children)) pending.push(...entry.children);
  }
  return false;
}
