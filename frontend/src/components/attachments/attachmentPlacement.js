import { parentSchema, spanAttachmentSchema } from "./contract";

// Pure helpers over the per-span attachment projection the trace API has
// already authorized. A media location never comes from span input/output or
// attributes here; only the resolver hands one out.

const MAX_FRAMES = 5000;

/** A span's attachment rows that pass the contract; bad rows are skipped. */
export function readSpanAttachments(span) {
  const rows = Array.isArray(span?.attachments)
    ? span.attachments.slice(0, 64)
    : [];
  return rows.flatMap((row) => {
    const parsed = spanAttachmentSchema.safeParse(row);
    return parsed.success ? [parsed.data] : [];
  });
}

/** The resolver parent built from the span's own ids, or null if invalid. */
export function spanParent(span) {
  const parsed = parentSchema.safeParse({
    trace_id: typeof span?.trace === "string" ? span.trace : span?.trace_id,
    span_id: span?.id,
  });
  return parsed.success ? parsed.data : null;
}

/** How a reference renders. Screenshots go to the filmstrip, not the list. */
export function attachmentKind(reference) {
  if (reference.modality === "image")
    return reference.purpose === "computer_screenshot" ? "screenshot" : "image";
  if (reference.modality === "audio" || reference.modality === "video")
    return "media";
  return "file";
}

const directionLabels = { input: "Input", output: "Output", mixed: "Mixed" };

/** A 1-based description of the attachment's message position. */
export function positionLabel(reference) {
  const parts = [
    reference.role === "tool"
      ? "Tool result"
      : directionLabels[reference.direction],
  ];
  if (reference.message_index !== undefined)
    parts.push(`message ${reference.message_index + 1}`);
  if (reference.part_index !== undefined)
    parts.push(`part ${reference.part_index + 1}`);
  if (reference.tool_call_id) parts.push(`call ${reference.tool_call_id}`);
  return parts.join(" · ");
}

// Sort key: input before output, then message, then part. A missing index
// sorts after every real one.
const positionOrder = (reference) => [
  reference.direction === "output" ? 1 : 0,
  reference.message_index ?? 65536,
  reference.part_index ?? 65536,
];
function compareOrder(left, right) {
  for (let i = 0; i < left.length; i += 1)
    if (left[i] !== right[i]) return left[i] - right[i];
  return 0;
}

/** Non-screenshot attachments grouped by message position, in message order. */
export function groupByPosition(items) {
  const groups = new Map();
  items
    .map((item, index) => ({ item, index }))
    .sort(
      (a, b) =>
        compareOrder(
          positionOrder(a.item.reference),
          positionOrder(b.item.reference),
        ) || a.index - b.index,
    )
    .forEach(({ item }) => {
      const label = positionLabel(item.reference);
      if (!groups.has(label)) groups.set(label, []);
      groups.get(label).push(item);
    });
  return [...groups.entries()].map(([label, groupItems]) => ({
    label,
    items: groupItems,
  }));
}

// Role names as providers write them, mapped to the F01 Reference.role values.
const F01_ROLES = {
  user: "user",
  human: "user",
  assistant: "assistant",
  model: "assistant",
  ai: "assistant",
  tool: "tool",
  function: "tool",
  system: "system",
  developer: "system",
};

/**
 * The images to show inside one rendered chat message, in part order.
 *
 * Only the occurrence's own reference decides placement: it must have the
 * same direction and message_index as the rendered message and, if the
 * reference carries a role, that role must match the message's role too. The
 * role check catches the SDK's message array and the parsed trace messages
 * drifting out of step; an image that fails any check stays in the span's
 * Attachments list instead of landing on the wrong message. Screenshots stay
 * in the filmstrip, and a `mixed` direction is never shown inline.
 */
export function inlineImagesFor(items, { direction, messageIndex, role }) {
  if (direction !== "input" && direction !== "output") return [];
  if (!Number.isInteger(messageIndex) || messageIndex < 0) return [];
  const messageRole =
    typeof role === "string" ? F01_ROLES[role.toLowerCase()] : undefined;
  return items
    .map((item, index) => ({ item, index }))
    .filter(({ item: { reference } }) => {
      if (attachmentKind(reference) !== "image") return false;
      if (reference.direction !== direction) return false;
      if (reference.message_index !== messageIndex) return false;
      return reference.role === undefined || reference.role === messageRole;
    })
    .sort(
      (a, b) =>
        (a.item.reference.part_index ?? 65536) -
          (b.item.reference.part_index ?? 65536) || a.index - b.index,
    )
    .map(({ item }) => item);
}

/**
 * Which step a screenshot belongs to: its conversation turn when the
 * reference names both the conversation and the turn, otherwise its own span.
 * Message positions are only comparable inside a single step.
 */
function stepKey(frame) {
  const { conversation_id: conversation, turn_id: turn } = frame.item.reference;
  return conversation && turn
    ? `turn:${conversation}:${turn}`
    : `span:${frame.parent.span_id}`;
}

/**
 * Computer-use screenshots across a trace tree, in causal order.
 *
 * Steps (a conversation turn, or else a span) are ordered by when they first
 * started. Inside a step, frames follow their placement (input before output,
 * then message, then part), then the span's start time, then the order they
 * were found. So a tool span's screenshot without a message position is never
 * pushed behind later steps that have one. Two occurrences with the same
 * pixels remain two frames; one occurrence listed twice on a span shows once.
 */
export function collectScreenshots(entries) {
  const frames = [];
  const seen = new Set();
  const stack = Array.isArray(entries) ? [...entries].reverse() : [];
  let order = 0;
  while (stack.length && frames.length < MAX_FRAMES) {
    const entry = stack.pop();
    const span = entry?.observation_span || {};
    const parent = spanParent(span);
    if (parent) {
      for (const item of readSpanAttachments(span)) {
        if (attachmentKind(item.reference) !== "screenshot") continue;
        const key = `${parent.span_id}/${item.reference.occurrence_id}`;
        if (seen.has(key)) continue;
        seen.add(key);
        frames.push({
          key,
          item,
          parent,
          spanName: typeof span.name === "string" ? span.name : "",
          startTime: Date.parse(span.start_time) || 0,
          order: (order += 1),
        });
      }
    }
    // Depth-first, children in their listed order.
    if (Array.isArray(entry?.children))
      for (let i = entry.children.length - 1; i >= 0; i -= 1)
        stack.push(entry.children[i]);
  }
  // The earliest frame of each step fixes where the whole step sorts.
  const steps = new Map();
  for (const frame of frames) {
    const step = stepKey(frame);
    const first = steps.get(step);
    if (
      !first ||
      frame.startTime < first.startTime ||
      (frame.startTime === first.startTime && frame.order < first.order)
    )
      steps.set(step, { startTime: frame.startTime, order: frame.order });
  }
  const stepOf = (frame) => steps.get(stepKey(frame));
  return frames.sort((a, b) => {
    const left = stepOf(a);
    const right = stepOf(b);
    return (
      left.startTime - right.startTime ||
      left.order - right.order ||
      compareOrder(
        positionOrder(a.item.reference),
        positionOrder(b.item.reference),
      ) ||
      a.startTime - b.startTime ||
      a.order - b.order
    );
  });
}

/**
 * Coarse, existence-safe text for an attachment that cannot be shown:
 * not_found and unavailable read the same.
 */
export const unavailableLabels = {
  pending: "Waiting for the trace",
  pending_upload: "Uploading",
  importing: "Importing",
  validating: "Validating",
  partial: "Incomplete capture",
  failed: "Could not be prepared",
  not_found: "Unavailable",
  expired: "Expired",
  deleted: "Deleted",
  unavailable: "Unavailable",
};
