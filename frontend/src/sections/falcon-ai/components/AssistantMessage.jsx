import React, { useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";
import IconButton from "@mui/material/IconButton";
import Iconify from "src/components/iconify";
import useFalconStore from "../store/useFalconStore";
import TextBlock from "./TextBlock";
import { asksInText } from "../helpers/confirmation";
import { groupBlocks, isHeld, settleHeld } from "../helpers/toolTrail";
import ThinkingTrail from "./ThinkingTrail";
import CompletionCard from "./CompletionCard";
import ConfirmationCard from "./ConfirmationCard";

// The question a reply answers: the nearest user message before it.
function questionBefore(messages, id) {
  const index = messages.findIndex((m) => m.id === id);
  for (let i = index - 1; i >= 0; i -= 1) {
    if (messages[i].role === "user") return messages[i].content || null;
  }
  return null;
}

const messagesAfter = (messages, id) =>
  messages.slice(messages.findIndex((m) => m.id === id) + 1);

// `store` is the chat this reply belongs to: an embedded chat (Imagine) keeps
// its own, so its replies must not read the sidebar's streaming state.
export default function AssistantMessage({
  message,
  onFeedback,
  onAnswer,
  store: useChatStore = useFalconStore,
}) {
  const [hovered, setHovered] = useState(false);
  const [feedback, setFeedback] = useState(message.feedback || null);
  const toolCalls = message.tool_calls || [];
  const blocks = message.blocks || [];
  const hasBlocks = blocks.length > 0;
  const isStreaming = useChatStore((s) => s.isStreaming);
  const streamingMessageId = useChatStore((s) => s.streamingMessageId);
  const setPendingPrompt = useChatStore((s) => s.setPendingPrompt);
  const isThisStreaming = isStreaming && streamingMessageId === message.id;
  const isEmpty =
    !message.content && toolCalls.length === 0 && !hasBlocks && !message.error;
  // A reply that ended with nothing in it: a failed answer (a reload keeps the
  // empty reply but not its error) or one stopped before any text.
  const noAnswer = isEmpty && !isThisStreaming && !message.completion_card;
  const failed = !isThisStreaming && (Boolean(message.error) || noAnswer);

  const hasHeld = toolCalls.some(isHeld);
  const nextCalls = useChatStore((s) =>
    hasHeld
      ? messagesAfter(s.messages, message.id).find(
          // One that was stopped before its first word did nothing with it.
          (m) =>
            m.role === "assistant" && (m.content || m.tool_calls?.length > 0),
        )?.tool_calls
      : undefined,
  );
  const isLast = useChatStore(
    (s) =>
      !hasHeld ||
      messagesAfter(s.messages, message.id).every((m) => m.role !== "user"),
  );
  const settle = (calls) =>
    settleHeld(calls, {
      confirmation: message.confirmation,
      isAsking: isThisStreaming || (isLast && asksInText(message.content)),
      nextCalls,
    });

  // Puts the question back in the message box, focused, to send again.
  const askAgain = () => {
    const question = questionBefore(
      useChatStore.getState().messages,
      message.id,
    );
    if (question) setPendingPrompt(question);
  };

  return (
    <Box
      sx={{
        px: 0,
        py: 0.75,
        maxWidth: 800,
        width: "100%",
        mx: "auto",
      }}
      onMouseEnter={() => setHovered(true)}
      onMouseLeave={() => setHovered(false)}
    >
      {/* Content area — no bubble, no avatar */}
      <Box sx={{ minWidth: 0, overflow: "hidden" }}>
        {/* Loading indicator when empty and streaming */}
        {isEmpty && isThisStreaming && (
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              gap: 1.5,
              py: 1,
            }}
          >
            <Box
              sx={{
                display: "flex",
                gap: 0.5,
                alignItems: "center",
              }}
            >
              {[0, 1, 2].map((i) => (
                <Box
                  key={i}
                  sx={{
                    width: 6,
                    height: 6,
                    borderRadius: "50%",
                    bgcolor: "text.disabled",
                    animation: "falcon-dot-pulse 1.4s ease-in-out infinite",
                    animationDelay: `${i * 0.2}s`,
                    "@keyframes falcon-dot-pulse": {
                      "0%, 80%, 100%": {
                        opacity: 0.3,
                        transform: "scale(0.8)",
                      },
                      "40%": { opacity: 1, transform: "scale(1)" },
                    },
                  }}
                />
              ))}
            </Box>
          </Box>
        )}

        {/* Content blocks — sequential rendering */}
        {hasBlocks ? (
          groupBlocks(blocks).map((block) => {
            if (block.type === "text" && block.content) {
              return <TextBlock key={block.id} content={block.content} />;
            }
            if (block.type === "trail") {
              return (
                <ThinkingTrail
                  key={block.id}
                  toolCalls={settle(block.toolCalls)}
                  isStreaming={isThisStreaming}
                />
              );
            }
            if (block.type === "completion_card" && block.card) {
              return <CompletionCard key={block.id} card={block.card} />;
            }
            if (block.type === "confirmation" && message.confirmation) {
              return (
                <ConfirmationCard
                  key={block.id}
                  question={message.confirmation}
                  busy={isStreaming}
                  onAnswer={onAnswer}
                />
              );
            }
            return null;
          })
        ) : (
          <>
            {toolCalls.length > 0 && (
              <ThinkingTrail
                toolCalls={settle(toolCalls)}
                isStreaming={isThisStreaming}
              />
            )}
            <TextBlock content={message.content} />
          </>
        )}

        {message.error && (
          <Typography
            variant="body2"
            sx={{
              mt: 0.5,
              color: "error.main",
              fontSize: 11,
            }}
          >
            {message.error}
          </Typography>
        )}

        {noAnswer && (
          <Typography
            variant="body2"
            sx={{ mt: 0.5, color: "text.secondary", fontSize: 12 }}
          >
            Falcon didn&apos;t answer this message.
          </Typography>
        )}

        {message.stopped && !isThisStreaming && !isEmpty && (
          <Typography
            variant="body2"
            sx={{ mt: 0.5, color: "text.secondary", fontSize: 12 }}
          >
            Stopped. This answer isn&apos;t finished.
          </Typography>
        )}

        {failed && (
          <Button
            size="small"
            color="inherit"
            onClick={askAgain}
            title="Put the question back in the message box"
            startIcon={<Iconify icon="solar:restart-linear" width={13} />}
            sx={{
              mt: 0.5,
              px: 1,
              color: "text.secondary",
              "&:hover": { color: "text.primary" },
            }}
          >
            Ask again
          </Button>
        )}

        {/* Completion card — only for legacy messages without blocks */}
        {!hasBlocks && message.completion_card && (
          <CompletionCard card={message.completion_card} />
        )}

        {/* Persistent loading indicator while streaming — shows between tool calls and during LLM thinking */}
        {isThisStreaming && message.waiting && (
          <Typography
            role="status"
            variant="body2"
            sx={{ mt: 0.5, color: "text.secondary", fontSize: 12 }}
          >
            {message.waiting}
          </Typography>
        )}
        {isThisStreaming && !isEmpty && (
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              gap: 0.75,
              mt: 1.5,
              mb: 0.5,
            }}
          >
            <Box sx={{ display: "flex", gap: 0.4, alignItems: "center" }}>
              {[0, 1, 2].map((i) => (
                <Box
                  key={i}
                  sx={{
                    width: 5,
                    height: 5,
                    borderRadius: "50%",
                    bgcolor: "text.disabled",
                    animation: "falcon-dot-pulse 1.4s ease-in-out infinite",
                    animationDelay: `${i * 0.2}s`,
                    "@keyframes falcon-dot-pulse": {
                      "0%, 80%, 100%": {
                        opacity: 0.3,
                        transform: "scale(0.8)",
                      },
                      "40%": { opacity: 1, transform: "scale(1)" },
                    },
                  }}
                />
              ))}
            </Box>
          </Box>
        )}
      </Box>

      {/* Actions — show on hover, feedback persists */}
      {!isThisStreaming &&
        (message.content || toolCalls.length > 0 || hasBlocks) && (
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              gap: 0.25,
              mt: 0.5,
              height: 24,
              opacity: hovered || feedback ? 1 : 0,
              transition: "opacity 0.15s ease",
            }}
          >
            <IconButton
              size="small"
              onClick={() => {
                navigator.clipboard.writeText(message.content || "");
              }}
              sx={{
                color: "text.disabled",
                "&:hover": { color: "text.secondary" },
              }}
              title="Copy"
            >
              <Iconify icon="solar:copy-linear" width={13} />
            </IconButton>

            <IconButton
              size="small"
              onClick={() => {
                const val = feedback === "up" ? null : "up";
                setFeedback(val);
                onFeedback?.(message.id, val);
              }}
              sx={{
                color: feedback === "up" ? "primary.main" : "text.disabled",
                "&:hover": {
                  color: feedback === "up" ? "primary.main" : "text.secondary",
                },
              }}
              title="Good response"
            >
              <Iconify
                icon={
                  feedback === "up" ? "solar:like-bold" : "solar:like-linear"
                }
                width={13}
              />
            </IconButton>

            <IconButton
              size="small"
              onClick={() => {
                const val = feedback === "down" ? null : "down";
                setFeedback(val);
                onFeedback?.(message.id, val);
              }}
              sx={{
                color: feedback === "down" ? "error.main" : "text.disabled",
                "&:hover": {
                  color: feedback === "down" ? "error.main" : "text.secondary",
                },
              }}
              title="Bad response"
            >
              <Iconify
                icon={
                  feedback === "down"
                    ? "solar:dislike-bold"
                    : "solar:dislike-linear"
                }
                width={13}
              />
            </IconButton>
          </Box>
        )}
    </Box>
  );
}

AssistantMessage.propTypes = {
  message: PropTypes.shape({
    id: PropTypes.string,
    content: PropTypes.string,
    created_at: PropTypes.string,
    error: PropTypes.string,
    feedback: PropTypes.string,
    stopped: PropTypes.bool,
    waiting: PropTypes.string,
    completion_card: PropTypes.object,
    confirmation: PropTypes.object,
    tool_calls: PropTypes.array,
    blocks: PropTypes.arrayOf(
      PropTypes.shape({
        id: PropTypes.string,
        type: PropTypes.oneOf([
          "text",
          "tool_call",
          "completion_card",
          "confirmation",
        ]),
        content: PropTypes.string,
        toolCall: PropTypes.object,
        card: PropTypes.object,
      }),
    ),
  }).isRequired,
  onFeedback: PropTypes.func,
  onAnswer: PropTypes.func,
  store: PropTypes.func,
};
