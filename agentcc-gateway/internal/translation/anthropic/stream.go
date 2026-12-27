// Package anthropic — OpenAI stream chunks → Anthropic SSE events.
//
// The Anthropic stream event sequence is:
//
//	message_start
//	  → content_block_start (index 0)
//	  → content_block_delta* (index 0)
//	  → content_block_stop  (index 0)
//	  → content_block_start (index 1)  ← new block (tool_use, thinking, …)
//	  → …
//	  → message_delta
//	  → message_stop
//
// OpenAI streams emit undifferentiated chat.completion.chunk events. We must
// synthesize boundary events. Emit each event as soon as it is usable; only
// incomplete tool identity and argument prefixes need bounded buffering.
package anthropic

import (
	"context"
	"encoding/json"
	"fmt"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// ─── State machine ────────────────────────────────────────────────────────────

// streamState tracks the evolving state of one Anthropic stream.
type streamState struct {
	messageStarted        bool
	messageID             string
	currentBlockIdx       int
	currentBlockType      string // "text" | "tool_use" | ""
	tools                 map[int]*streamTool
	toolOrder             []int
	toolBytes             int
	pendingStopReason     string
	pendingUsage          *models.Usage
	startStatedCache      bool
	startStatedCacheWrite bool
	// toolNameMapping maps truncated tool name → original name, populated
	// when the caller used WithMapping. Applied on tool_use content_block_start
	// emission so the SDK sees the original name the client sent.
	toolNameMapping map[string]string
}

// StreamEventsFromCanonical converts a channel of OpenAI StreamChunks into a
// channel of Anthropic SSE event byte slices.
//
// Each emitted element on the returned channel is a complete SSE frame:
//
//	event: content_block_delta\ndata: {...}\n\n
//
// The error channel carries at most one non-nil error (upstream stream failure)
// followed by a close. The events channel is always closed before or at the
// same time as the error channel.
func (t *Translator) StreamEventsFromCanonical(
	ctx context.Context,
	rc *models.RequestContext,
	chunks <-chan models.StreamChunk,
) (<-chan []byte, <-chan error) {
	return streamEvents(ctx, rc, chunks, nil)
}

// StreamEventsFromCanonicalWithMapping is the streaming counterpart of
// ResponseFromCanonicalWithMapping — pass the tool_name_mapping captured at
// request time so the stream state machine can restore truncated tool names
// on content_block_start events. Handlers that have
// canonicalReq.Extra["tool_name_mapping"] should call this variant; others
// can use StreamEventsFromCanonical.
func (t *Translator) StreamEventsFromCanonicalWithMapping(
	ctx context.Context,
	rc *models.RequestContext,
	chunks <-chan models.StreamChunk,
	toolNameMapping map[string]string,
) (<-chan []byte, <-chan error) {
	return streamEvents(ctx, rc, chunks, toolNameMapping)
}

func streamEvents(
	ctx context.Context,
	rc *models.RequestContext,
	chunks <-chan models.StreamChunk,
	toolNameMapping map[string]string,
) (<-chan []byte, <-chan error) {
	redactForCaller := models.CallerRedactor(ctx, rc)
	events := make(chan []byte, 64)
	errs := make(chan error, 1)

	go func() {
		// Close order matters: events must close BEFORE errs so the handler's
		// select drains all buffered events before seeing the err-channel
		// terminator. Without this, final message_delta/message_stop events
		// can sit in the buffered events channel while the handler returns
		// on !ok from errs. LIFO: registered first runs last → errs last.
		defer close(errs)
		defer close(events)

		state := &streamState{
			currentBlockIdx: -1, // no block started yet
			toolNameMapping: toolNameMapping,
		}

		for {
			select {
			case <-ctx.Done():
				return

			case chunk, ok := <-chunks:
				if !ok {
					// End every indexed tool, including split identity/name prefixes.
					if err := finishTools(ctx, state, events); err != nil {
						errs <- err
						emitStreamError(ctx, redactForCaller, events, err)
						return
					}
					// Stream closed — flush any pending stop reason. One that never got
					// a reason says so when a call was cut: older tool runners run it.
					if state.pendingStopReason == "" && state.cutInACall() {
						state.pendingStopReason = "max_tokens"
					}
					if state.pendingStopReason != "" {
						flushPendingStop(ctx, state, events)
					} else if state.currentBlockType != "" {
						// Graceful close without a finish_reason: emit a block stop.
						emit(ctx, events, sseFrame("content_block_stop", ContentBlockStopEvent{
							Type:  "content_block_stop",
							Index: state.currentBlockIdx,
						}))
					}
					// Emit message_stop if we opened a message.
					if state.messageStarted {
						emit(ctx, events, sseFrame("message_stop", MessageStopEvent{Type: "message_stop"}))
					}
					return
				}

				if err := handleChunk(ctx, state, chunk, events); err != nil {
					errs <- err
					// Emit a format-native error event before closing.
					emitStreamError(ctx, redactForCaller, events, err)
					return
				}
			}
		}
	}()

	return events, errs
}

// handleChunk processes one OpenAI StreamChunk and emits the corresponding
// Anthropic SSE events onto the events channel.
func handleChunk(ctx context.Context, state *streamState, chunk models.StreamChunk, events chan<- []byte) error {
	// Usage may be split across metadata, the finish, and trailing reports.
	// A finish closes generation, not accounting: even a non-nil usage object
	// can be partial or superseded. Only canonical EOF seals the final report.
	// If a later chunk restates prompt tokens with zero cached tokens, clear
	// any earlier cached token count so it is not double-counted.
	if chunk.Usage != nil && chunk.Usage.PromptTokens > 0 && state.pendingUsage != nil {
		chunkCached := max(chunk.Usage.CachedTokens(), chunk.Usage.PromptDetails.CachedTokens)
		pendingCached := max(state.pendingUsage.CachedTokens(), state.pendingUsage.PromptDetails.CachedTokens)
		clearRead := chunkCached == 0 && pendingCached > 0
		clearWrite := chunk.Usage.PromptDetails.CacheWriteTokens == 0 && state.pendingUsage.PromptDetails.CacheWriteTokens > 0
		merged := models.MergeUsage(state.pendingUsage, chunk.Usage)
		if clearRead {
			merged.PromptDetails.CachedTokens = 0
			merged.PromptTokensDetails = nil
		} else if clearWrite {
			if merged.PromptDetails.CachedTokens == 0 && chunkCached > 0 {
				merged.PromptDetails.CachedTokens = chunkCached
			}
			merged.PromptDetails.CacheWriteTokens = 0
			merged.PromptTokensDetails = nil
		}
		if clearRead && clearWrite {
			merged.PromptDetails.CacheWriteTokens = 0
		}
		state.pendingUsage = merged
	} else {
		state.pendingUsage = models.MergeUsage(state.pendingUsage, chunk.Usage)
	}

	// First chunk: emit message_start.
	if !state.messageStarted {
		state.messageStarted = true
		state.messageID = chunk.ID
		if state.messageID == "" {
			state.messageID = generateMsgID()
		}

		start := chunk.Usage
		if start == nil {
			start = chunk.ProvisionalUsage
		}
		startUsage := dialectUsage(start)
		state.startStatedCache = startUsage.CacheReadInputTokens != nil
		state.startStatedCacheWrite = startUsage.CacheCreationInputTokens != nil
		emit(ctx, events, sseFrame("message_start", MessageStartEvent{
			Type: "message_start",
			Message: MessageStartMsg{
				ID:      state.messageID,
				Type:    "message",
				Role:    "assistant",
				Model:   chunk.Model,
				Content: []ContentBlock{},
				Usage:   startUsage,
			},
		}))
	}

	if len(chunk.Choices) == 0 {
		return nil
	}
	choice := chunk.Choices[0]
	delta := choice.Delta

	// RequestToCanonical reports thinking_unsupported. Ignore ReasoningContent,
	// as the non-stream response translators do: it is neither a signed native
	// thinking block nor visible text. Keep usage and finish metadata intact.

	// ── Text delta ─────────────────────────────────────────────────────────────
	if delta.Content != nil && *delta.Content != "" {
		if state.currentBlockType != "text" {
			// Close any open block.
			if state.currentBlockType != "" {
				emit(ctx, events, sseFrame("content_block_stop", ContentBlockStopEvent{
					Type:  "content_block_stop",
					Index: state.currentBlockIdx,
				}))
			}
			// Open a new text block.
			state.currentBlockIdx++
			state.currentBlockType = "text"
			emit(ctx, events, sseFrame("content_block_start", ContentBlockStartEvent{
				Type:  "content_block_start",
				Index: state.currentBlockIdx,
				ContentBlock: ContentBlock{
					Type: "text",
					Text: "",
				},
			}))
		}
		emit(ctx, events, sseFrame("content_block_delta", ContentBlockDeltaEvent{
			Type:  "content_block_delta",
			Index: state.currentBlockIdx,
			Delta: ContentDelta{
				Type: "text_delta",
				Text: *delta.Content,
			},
		}))
	}

	// ── Tool call deltas ───────────────────────────────────────────────────────
	for _, tc := range delta.ToolCalls {
		if err := toolDelta(ctx, state, tc, events); err != nil {
			return err
		}
	}

	// ── Finish reason ──────────────────────────────────────────────────────────
	// Don't emit stop events yet — OpenAI may send usage in a trailing chunk.
	if choice.FinishReason != nil && *choice.FinishReason != "" {
		if err := finishTools(ctx, state, events); err != nil {
			return err
		}
		state.pendingStopReason = streamStopReason(state, *choice.FinishReason)
		// Flush once when chunks close, after every trailing usage report.
		// This does not wait for the provider's auxiliary error channel.
	}

	return nil
}

// flushPendingStop emits content_block_stop (if in a block), message_delta,
// and message_stop, then resets the pending state.
func flushPendingStop(ctx context.Context, state *streamState, events chan<- []byte) {
	if state.currentBlockType != "" {
		emit(ctx, events, sseFrame("content_block_stop", ContentBlockStopEvent{
			Type:  "content_block_stop",
			Index: state.currentBlockIdx,
		}))
		state.currentBlockType = ""
	}

	deltaUsage := dialectUsage(state.pendingUsage)
	if state.startStatedCache && deltaUsage.CacheReadInputTokens == nil {
		zero := 0
		deltaUsage.CacheReadInputTokens = &zero
	}
	if state.startStatedCacheWrite && deltaUsage.CacheCreationInputTokens == nil {
		zero := 0
		deltaUsage.CacheCreationInputTokens = &zero
	}
	emit(ctx, events, sseFrame("message_delta", MessageDeltaEvent{
		Type: "message_delta",
		Delta: MessageDelta{
			StopReason: state.pendingStopReason,
		},
		// Cumulative, as Anthropic's message_delta usage is: a canonical
		// stream reports its usage only in its last chunks.
		Usage: deltaUsage,
	}))

	emit(ctx, events, sseFrame("message_stop", MessageStopEvent{Type: "message_stop"}))

	state.pendingStopReason = ""
	state.pendingUsage = nil
	state.messageStarted = false // so we don't double-emit on stream close
}

// emitStreamError sends a format-native error event onto the events channel.
func emitStreamError(ctx context.Context, redact func(string) string, events chan<- []byte, err error) {
	if redact == nil {
		redact = models.RedactForCaller
	}
	evt := StreamErrorEvent{
		Type: "error",
		Error: StreamError{
			Type:    "api_error",
			Message: redact(err.Error()),
		},
	}
	emit(ctx, events, sseFrame("error", evt))
}

// ─── SSE formatting ───────────────────────────────────────────────────────────

// sseFrame encodes an Anthropic SSE event into the wire bytes:
//
//	event: <name>\ndata: <json>\n\n
func sseFrame(eventName string, payload interface{}) []byte {
	data, err := json.Marshal(payload)
	if err != nil {
		data = []byte(fmt.Sprintf(`{"type":"error","error":{"type":"api_error","message":%q}}`, err.Error()))
	}
	frame := make([]byte, 0, len(eventName)+len(data)+16)
	frame = append(frame, "event: "...)
	frame = append(frame, eventName...)
	frame = append(frame, '\n')
	frame = append(frame, "data: "...)
	frame = append(frame, data...)
	frame = append(frame, '\n', '\n')
	return frame
}

// emit blocks until the event is sent or the context is cancelled.
// Non-blocking was wrong — dropping a content_block_start would desynchronize
// the SDK on the receiving end (subsequent content_block_delta events would
// reference an index that was never announced). Blocking + ctx-aware lets
// backpressure propagate up to the provider goroutine, which is what we want
// when the HTTP writer (network / slow client) falls behind.
func emit(ctx context.Context, ch chan<- []byte, frame []byte) {
	select {
	case ch <- frame:
	case <-ctx.Done():
	}
	answer.Taken(ctx, ch, len(frame))
}
