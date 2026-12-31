import React, { useState, useMemo } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  ButtonBase,
  DialogContent,
  Stack,
  Typography,
} from "@mui/material";
import { alpha } from "@mui/material/styles";
import { ClosableDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import Markdown, { isAllowedImageSrc } from "src/utils/safe-markdown";
import {
  replayBlockPropsForUrl,
  withoutUrlUserinfo,
} from "src/utils/replay-block";
import { ToolCallCard } from "src/components/tool-call/ToolCallCard";
import { MessageAttachments } from "src/components/attachments/SpanAttachments";
import { extractPartImageSrc } from "src/components/multimodal/extractMediaSrc";
import { normalizeMessageRole } from "src/utils/message-role";
import { messageBlockText, serializeMessageValue } from "src/utils/message-text";
import { nativePartText } from "src/components/traceDetailDrawer/DrawerRightRenderer/nativeGenAIMessages";

// Role badge colors — keyed into palette.accent so each mode gets its own hue;
// bg/border derive from the resolved accent via alpha for transparency
const ROLE_STYLES = {
  system: { accent: "neutral", icon: "solar:settings-linear" },
  user: { accent: "info", icon: "solar:user-linear" },
  assistant: { accent: "agent", icon: "solar:bot-linear" },
  model: { accent: "agent", icon: "solar:bot-linear" }, // Gemini uses "model" for assistant
  tool: { accent: "tool", icon: "solar:toolbox-linear" },
  developer: { accent: "pass", icon: "solar:code-linear" },
  function: { accent: "tool", icon: "solar:programming-linear" },
};

const getRoleStyle = (role) => {
  const key = normalizeMessageRole(role).toLowerCase();
  const base = Object.hasOwn(ROLE_STYLES, key) ? ROLE_STYLES[key] : ROLE_STYLES.user;
  return {
    ...base,
    color: `accent.${base.accent}`,
    bg: (t) => alpha(t.palette.accent[base.accent], 0.08),
    border: (t) => alpha(t.palette.accent[base.accent], 0.2),
  };
};

/** Detect OpenAI-format messages array */
export function isOpenAIMessages(input) {
  if (!input) return false;
  let data = input;
  if (typeof input === "string") {
    try {
      data = JSON.parse(input);
    } catch {
      return false;
    }
  }
  // Direct array of messages: [{role, content}] or [{role, parts}]
  if (
    Array.isArray(data) &&
    data.length > 0 &&
    data[0] != null &&
    typeof data[0] === "object" &&
    "role" in data[0]
  )
    return true;
  // Gemini/Vertex format: {contents: [{role, parts}], model: "..."}
  if (
    data != null &&
    typeof data === "object" &&
    !Array.isArray(data) &&
    data.contents &&
    Array.isArray(data.contents)
  )
    return true;
  return false;
}

/** Parse messages from input — handles OpenAI, Gemini/Vertex, and plain formats */
function parseMessages(input) {
  if (!input) return [];
  let data = input;
  if (typeof data === "string") {
    try {
      data = JSON.parse(data);
    } catch {
      return [];
    }
  }
  // Direct array: [{role, content}] or [{role, parts}]
  if (Array.isArray(data)) {
    return data.map(normalizeMessage);
  }
  // Gemini format: {contents: [{role, parts}], model: "..."}
  if (
    data != null &&
    typeof data === "object" &&
    data.contents &&
    Array.isArray(data.contents)
  ) {
    return data.contents.map(normalizeMessage);
  }
  return [];
}

const isRecord = (value) =>
  value != null && typeof value === "object" && !Array.isArray(value);
const isString = (value) => typeof value === "string";
const isOptionalString = (value) => value == null || isString(value);

// MessageCard renders a tool call's id as a key and its name as a label.
const isToolCall = (call) =>
  isRecord(call) &&
  isOptionalString(call.id) &&
  isOptionalString(call.name) &&
  (call.function == null ||
    (isRecord(call.function) && isOptionalString(call.function.name)));
const isToolCallList = (value) =>
  Array.isArray(value) && value.every(isToolCall);

// Metadata MessageCard reads, with the type it can render.
const MESSAGE_METADATA = {
  tool_calls: isToolCallList,
  toolCalls: isToolCallList,
  name: isString,
  tool_call_id: isString,
  toolCallId: isString,
};

/** Absent metadata is valid; present metadata must have a renderable type. */
function hasValidMessageMetadata(msg) {
  return Object.entries(MESSAGE_METADATA).every(
    ([key, isValid]) => msg[key] == null || isValid(msg[key]),
  );
}

const isPartList = (value) =>
  Array.isArray(value) &&
  value.every((part) => isString(part) || isRecord(part));

/** A record is a message when it has a non-empty string role, content the
 * renderer understands and well-typed metadata. */
function isMessageRecord(msg) {
  if (!isRecord(msg) || !isString(msg.role) || !msg.role) return false;
  const { content } = msg;
  const hasBody =
    isString(content) ||
    isPartList(content) ||
    // A reply in another field (refusal, function_call, audio) comes with
    // content: null; normalizeMessage shows such a message as its JSON.
    content === null ||
    (content === undefined &&
      (isPartList(msg.parts) ||
        (isToolCallList(msg.tool_calls) && msg.tool_calls.length > 0) ||
        (isToolCallList(msg.toolCalls) && msg.toolCalls.length > 0)));
  return hasBody && hasValidMessageMetadata(msg);
}

/** Normalize a message to {role, content} format (handles Gemini parts) */
function normalizeMessage(msg) {
  if (!msg || typeof msg !== "object")
    return { role: "unknown", content: [messageBlockText(msg)] };
  const role = normalizeMessageRole(msg.role);
  // Keep tool calls, name and tool call id only when they are well typed.
  const message = { ...msg, role };
  delete message.inlineImages;
  Object.entries(MESSAGE_METADATA).forEach(([key, isValid]) => {
    if (message[key] != null && !isValid(message[key])) delete message[key];
  });
  // OpenAI format: {role, content: "text" or [{type, text}]}
  if (msg.content != null) {
    if (typeof msg.content === "string")
      return { ...message, content: [msg.content] };
    if (Array.isArray(msg.content)) {
      const content = [];
      const inlineImages = [];
      msg.content.forEach((part) => {
        const imageSrc = extractPartImageSrc(part);
        if (imageSrc) {
          inlineImages.push(imageSrc);
          return;
        }
        content.push(nativePartText(part));
      });
      return {
        ...message,
        content,
        ...(inlineImages.length ? { inlineImages } : {}),
      };
    }
    return { ...message, content: [serializeMessageValue(msg.content)] };
  }
  // Gemini format: {role, parts: [{text: "..."}]}
  if (msg.parts && Array.isArray(msg.parts)) {
    const content = [];
    const inlineImages = [];
    msg.parts.forEach((part) => {
      if (typeof part === "string") {
        content.push(part);
        return;
      }
      const imageSrc = extractPartImageSrc(part);
      if (imageSrc) {
        inlineImages.push(imageSrc);
        const textValue =
          part && typeof part === "object"
            ? Object.getOwnPropertyDescriptor(part, "text")?.value
            : undefined;
        if (textValue != null && textValue !== "") {
          content.push(messageBlockText(part));
        }
        return;
      }
      if (part && Object.hasOwn(part, "text")) {
        content.push(messageBlockText(part));
        return;
      }
      const call = part?.functionCall || part?.function_call;
      if (call) {
        content.push(
          `**Tool call:** \`${messageBlockText(call.name)}\`\n\`\`\`json\n${serializeMessageValue(call.args, 2)}\n\`\`\``,
        );
        return;
      }
      // Native OTel GenAI text parts are {type: "text", content}.
      content.push(nativePartText(part));
    });
    return {
      ...message,
      content,
      ...(inlineImages.length ? { inlineImages } : {}),
    };
  }
  // The JSON body already shows any tool calls; do not render them twice.
  delete message.tool_calls;
  delete message.toolCalls;
  return { ...message, content: [serializeMessageValue(msg)] };
}

/** Output alone can select the chat view; keep a non-message input visible. */
function scalarInputMessages(input) {
  if (input == null || input === "") return [];
  let data = input;
  if (typeof input === "string") {
    try {
      data = JSON.parse(input);
    } catch {
      return [{ role: "user", content: [input] }];
    }
  }
  if (data == null || Array.isArray(data)) return [];
  const text = typeof input === "string" ? input : serializeMessageValue(input);
  return [{ role: "user", content: [text] }];
}

// ToolCallCard uses JSON.stringify, which throws on cycles; serialize first.
const toolCallArguments = (call) => {
  const args = call.function?.arguments || call.arguments || "";
  return isString(args) ? args : serializeMessageValue(args, 2);
};

function remoteImageHost(src) {
  try {
    const parsed = new URL(src);
    if (parsed.protocol === "http:" || parsed.protocol === "https:") {
      return parsed.host;
    }
  } catch {
    return "";
  }
  return "";
}

const InlineMessageImage = ({ src, label }) => {
  const [approvedSrc, setApprovedSrc] = useState(null);
  const [failedSrc, setFailedSrc] = useState(null);
  const [zoomSrc, setZoomSrc] = useState(null);

  const safeSrc = withoutUrlUserinfo(src);
  const replayProps = replayBlockPropsForUrl(src);
  const canRenderImage = isAllowedImageSrc(src) || approvedSrc === src;

  if (!canRenderImage) {
    const host = remoteImageHost(src);
    return (
      <Box
        {...replayProps}
        sx={{
          display: "flex",
          flexDirection: "column",
          alignItems: "center",
          justifyContent: "center",
          gap: 0.75,
          height: 120,
          width: "100%",
          border: "1px dashed",
          borderColor: "divider",
          borderRadius: "4px",
          bgcolor: "background.default",
          px: 1.5,
          textAlign: "center",
        }}
      >
        <Typography
          variant="caption"
          color="text.secondary"
          noWrap
          sx={{ maxWidth: "100%" }}
        >
          {host ? `External image (${host})` : "External image"}
        </Typography>
        <Button
          type="button"
          size="small"
          variant="outlined"
          aria-label={
            host ? `Load image (${label}) from ${host}` : `Load image (${label})`
          }
          onClick={(event) => {
            event.stopPropagation();
            setApprovedSrc(src);
          }}
        >
          Load image
        </Button>
      </Box>
    );
  }

  if (failedSrc === src) {
    return (
      <Box
        role="status"
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          height: 120,
          width: "100%",
          border: "1px dashed",
          borderColor: "divider",
          borderRadius: "4px",
          px: 1,
        }}
      >
        <Typography variant="caption" color="text.secondary">
          Unavailable
        </Typography>
      </Box>
    );
  }

  return (
    <>
      <ButtonBase
        type="button"
        {...replayProps}
        onClick={() => setZoomSrc(src)}
        aria-label={`Open ${label} at full size`}
        sx={{
          display: "block",
          width: "100%",
          border: "1px solid",
          borderColor: "divider",
          borderRadius: "4px",
          overflow: "hidden",
          bgcolor: "background.default",
          "&:focus-visible": {
            outline: "2px solid",
            outlineColor: "primary.main",
          },
        }}
      >
        <Box
          component="img"
          src={safeSrc}
          alt={label}
          loading="lazy"
          referrerPolicy="no-referrer"
          onError={() => setFailedSrc(src)}
          sx={{
            display: "block",
            width: "100%",
            height: 120,
            objectFit: "contain",
          }}
        />
      </ButtonBase>
      <ClosableDialog
        open={zoomSrc === src}
        onClose={() => setZoomSrc(null)}
        closeLabel="Close preview"
        maxWidth="lg"
        PaperProps={{ "aria-label": `${label} (full size)` }}
      >
        <DialogContent sx={{ p: 2, display: "flex", justifyContent: "center" }}>
          <Box
            component="img"
            {...replayProps}
            src={safeSrc}
            alt={label}
            referrerPolicy="no-referrer"
            sx={{
              maxWidth: "85vw",
              maxHeight: "80vh",
              objectFit: "contain",
              display: "block",
            }}
          />
        </DialogContent>
      </ClosableDialog>
    </>
  );
};

InlineMessageImage.propTypes = {
  src: PropTypes.string.isRequired,
  label: PropTypes.string.isRequired,
};

// ── Single Message Card ──
const MessageCard = ({ message, position }) => {
  const role = normalizeMessageRole(message.role, "user");
  const style = getRoleStyle(role);
  const content = message.content;
  const inlineImages = Array.isArray(message.inlineImages)
    ? message.inlineImages
    : [];
  const toolCalls = message.tool_calls || message.toolCalls;
  const toolCallId = message.tool_call_id || message.toolCallId;
  const name = message.name;

  // Content can be string, array of strings, array of content parts, or null
  const textContent = useMemo(() => {
    if (content == null) return "";
    if (typeof content === "string") return content;
    if (Array.isArray(content)) {
      return content.map(messageBlockText).join("\n\n");
    }
    return serializeMessageValue(content, 2);
  }, [content]);

  return (
    <Box
      sx={{
        border: "1px solid",
        borderColor: style.border,
        borderRadius: "6px",
        overflow: "hidden",
      }}
    >
      {/* Role header — excluded from find-in-page */}
      <Box
        data-search-skip="true"
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 0.5,
          px: 1.5,
          py: 0.5,
          bgcolor: style.bg,
        }}
      >
        <Iconify icon={style.icon} width={13} sx={{ color: style.color }} />
        <Typography
          sx={{
            fontSize: 11,
            fontWeight: 600,
            color: style.color,
            textTransform: "capitalize",
          }}
        >
          {role}
        </Typography>
        {name && (
          <Typography sx={{ fontSize: 11, color: style.color, opacity: 0.7 }}>
            : {name}
          </Typography>
        )}
        {toolCallId && (
          <Typography
            sx={{
              fontSize: 11,
              color: "text.disabled",
              ml: "auto",
              fontFamily: "monospace",
            }}
          >
            {toolCallId}
          </Typography>
        )}
      </Box>

      {/* Content */}
      {(textContent || inlineImages.length === 0) && (
        <Box
          sx={{
            px: 1.5,
            py: 1,
            // Message text at the UI default (12/18), like the rest of the
            // drawer; markdown blocks inherit it rather than the 13px body.
            fontSize: 11,
            lineHeight: "16px",
            color: "text.primary",
            "& p, & li, & td, & th": {
              fontSize: "inherit",
              lineHeight: "inherit",
            },
            "& p": { m: 0 },
            "& pre": {
              whiteSpace: "pre-wrap",
              overflowWrap: "anywhere",
              fontSize: 11,
            },
          }}
        >
          {textContent ? (
            <Markdown>{textContent}</Markdown>
          ) : (
            <Typography
              sx={{ fontSize: 11, color: "text.disabled", fontStyle: "italic" }}
            >
              (empty)
            </Typography>
          )}
        </Box>
      )}

      {/* Inline images carried in message content parts */}
      {inlineImages.length > 0 && (
        <Box
          data-search-skip="true"
          aria-label="Inline message images"
          sx={{
            display: "grid",
            gridTemplateColumns: "repeat(auto-fill, minmax(160px, 1fr))",
            gap: 1,
            px: 1.5,
            pt: textContent ? 0 : 1,
            pb: 1,
          }}
        >
          {inlineImages.map((src, index) => (
            <InlineMessageImage
              key={`${index}-${src.length}-${src.slice(-24)}`}
              src={src}
              label={`Message image ${index + 1}`}
            />
          ))}
        </Box>
      )}

      {/* Images attached to this message. They come from the span view's
          SpanAttachmentsProvider; without one, nothing renders here. */}
      {position && (
        <MessageAttachments
          direction={position.direction}
          messageIndex={position.messageIndex}
          role={role}
        />
      )}

      {/* Tool calls within this message */}
      {toolCalls?.length > 0 && (
        <Box sx={{ px: 1.5, pb: 1 }}>
          {toolCalls.map((tc, i) => (
            <ToolCallCard
              key={tc.id || i}
              toolCall={{
                name: tc.function?.name || tc.name || "tool",
                arguments: toolCallArguments(tc),
              }}
            />
          ))}
        </Box>
      )}
    </Box>
  );
};

MessageCard.propTypes = {
  message: PropTypes.object.isRequired,
  // Where the message sits in its own list, as attachment references name it.
  position: PropTypes.shape({
    direction: PropTypes.oneOf(["input", "output"]).isRequired,
    messageIndex: PropTypes.number.isRequired,
  }),
};

// ── ChatMessageView ──
const ChatMessageView = ({
  input,
  output,
  model,
  provider,
  promptTokens,
  completionTokens,
  totalTokens,
  attrInputMessages,
  attrOutputMessages,
}) => {
  const [showAll, setShowAll] = useState(false);
  // Prefer attribute-extracted messages (from span_attributes like llm.inputMessages)
  // Fall back to parsing raw input as OpenAI messages format
  const messages = useMemo(() => {
    if (attrInputMessages?.length > 0)
      return attrInputMessages.map(normalizeMessage);
    const parsed = parseMessages(input);
    return parsed.length > 0 ? parsed : scalarInputMessages(input);
  }, [input, attrInputMessages]);

  // Parse output — prefer attribute-extracted, fall back to raw output
  const outputMessages = useMemo(() => {
    if (attrOutputMessages?.length > 0) {
      return attrOutputMessages.map(normalizeMessage);
    }
    if (output == null || output === "") return [];
    let data = output;
    if (typeof data === "string") {
      try {
        data = JSON.parse(data);
      } catch {
        return [{ role: "assistant", content: [output] }];
      }
    }
    if (data == null || (Array.isArray(data) && data.length === 0)) return [];
    // Arrays of messages are separate messages. Any other array, such as
    // structured-output records, stays visible as JSON reply blocks.
    if (Array.isArray(data) && data.every(isMessageRecord)) {
      return data.map(normalizeMessage);
    }
    // Raw OpenAI completion: {choices: [{message: {role, content}}]}.
    if (typeof data.choices?.[0]?.message?.role === "string") {
      return [normalizeMessage(data.choices[0].message)];
    }
    // Gemini output: {content: {role: "model", parts: [{text: "..."}]}}
    if (typeof data === "object" && data.content && data.content.role) {
      return [normalizeMessage(data.content)];
    }
    // OpenAI: {role, content}
    if (typeof data === "object" && data.role) return [normalizeMessage(data)];
    if (
      typeof data === "object" &&
      data.content &&
      typeof data.content === "string"
    ) {
      return [{ role: "assistant", content: [data.content] }];
    }
    // Raw output may be content blocks or a JSON scalar, not a message envelope.
    // Keep unknown blocks as JSON rather than silently hiding the model's reply.
    return [normalizeMessage({ role: "assistant", content: data })];
  }, [output, attrOutputMessages]);

  // Every message keeps its index within its own list (input or output):
  // that index is what an attachment reference's message_index points at.
  const allMessages = useMemo(() => {
    const placed = (direction) => (message, messageIndex) => ({
      message,
      position: { direction, messageIndex },
    });
    return [
      ...messages.map(placed("input")),
      ...outputMessages.map(placed("output")),
    ];
  }, [messages, outputMessages]);

  const COLLAPSE_THRESHOLD = 4;
  const shouldCollapse = allMessages.length > COLLAPSE_THRESHOLD && !showAll;
  const visibleMessages = shouldCollapse
    ? [allMessages[0], ...allMessages.slice(-3)]
    : allMessages;
  const hiddenCount = allMessages.length - visibleMessages.length;

  return (
    <Stack spacing={1}>
      {/* Model + tokens header */}
      {(model || promptTokens > 0 || totalTokens > 0) && (
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1,
            flexWrap: "wrap",
          }}
        >
          {model && (
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                gap: 0.5,
                px: 1,
                py: 0.25,
                bgcolor: "background.neutral",
                borderRadius: "4px",
                border: "1px solid",
                borderColor: "divider",
              }}
            >
              <Iconify
                icon="solar:brain-linear"
                width={13}
                sx={{ color: "text.secondary" }}
              />
              <Typography
                sx={{ fontSize: 11, fontWeight: 600, color: "text.primary" }}
              >
                {model}
              </Typography>
              {provider && (
                <Typography sx={{ fontSize: 11, color: "text.secondary" }}>
                  ({provider})
                </Typography>
              )}
            </Box>
          )}
          {promptTokens > 0 || totalTokens > 0 ? (
            <Box
              sx={{
                display: "inline-flex",
                alignItems: "center",
                gap: 0.25,
                fontSize: 11,
                color: "text.secondary",
              }}
            >
              {promptTokens > 0 ? (
                <>
                  <Typography component="span" sx={{ fontSize: 11 }}>
                    {promptTokens.toLocaleString()}
                  </Typography>
                  <Iconify
                    icon="solar:arrow-down-linear"
                    width={11}
                    sx={{ color: "text.secondary" }}
                  />
                  <Box component="span" sx={{ mx: 0.25 }}>
                    {" "}
                  </Box>
                  <Typography component="span" sx={{ fontSize: 11 }}>
                    {(completionTokens || 0).toLocaleString()}
                  </Typography>
                  <Iconify
                    icon="solar:arrow-up-linear"
                    width={11}
                    sx={{ color: "text.secondary" }}
                  />
                  {totalTokens > 0 ? (
                    <Typography component="span" sx={{ fontSize: 11, ml: 0.5 }}>
                      (Σ {totalTokens.toLocaleString()})
                    </Typography>
                  ) : null}
                </>
              ) : (
                <Typography component="span" sx={{ fontSize: 11 }}>
                  {totalTokens.toLocaleString()} tokens
                </Typography>
              )}
            </Box>
          ) : null}
        </Box>
      )}

      {/* Messages */}
      {shouldCollapse && (
        <>
          <MessageCard
            message={visibleMessages[0].message}
            position={visibleMessages[0].position}
          />
          <Button
            size="small"
            variant="text"
            fullWidth
            onClick={() => setShowAll(true)}
          >
            Show {hiddenCount} more message{hiddenCount > 1 ? "s" : ""}...
          </Button>
          {visibleMessages.slice(1).map((entry, i) => (
            <MessageCard
              key={i + 1}
              message={entry.message}
              position={entry.position}
            />
          ))}
        </>
      )}
      {!shouldCollapse &&
        allMessages.map((entry, i) => (
          <MessageCard
            key={i}
            message={entry.message}
            position={entry.position}
          />
        ))}

      {showAll && allMessages.length > COLLAPSE_THRESHOLD && (
        <Button
          size="small"
          variant="text"
          fullWidth
          onClick={() => setShowAll(false)}
        >
          Collapse messages
        </Button>
      )}
    </Stack>
  );
};

ChatMessageView.propTypes = {
  input: PropTypes.any,
  output: PropTypes.any,
  model: PropTypes.string,
  provider: PropTypes.string,
  promptTokens: PropTypes.number,
  completionTokens: PropTypes.number,
  totalTokens: PropTypes.number,
  attrInputMessages: PropTypes.array,
  attrOutputMessages: PropTypes.array,
};

export default React.memo(ChatMessageView);
