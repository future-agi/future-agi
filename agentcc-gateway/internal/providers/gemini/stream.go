package gemini

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// streamState tracks state across Gemini stream events.
type streamState struct {
	model             string
	chunkID           string
	created           int64
	toolCallIdx       int                     // tracks incrementing index for tool calls across chunks
	sawToolCall       bool                    // any tool call emitted so far in this stream
	sawPart           bool                    // any usable candidate part emitted so far in this stream
	pendingThoughtSig string                  // signature seen on a preceding non-call part
	media             *models.MediaEvidence   // of every chunk so far
	begun             bool                    // the model has begun, if only to think, which can give no chunk
	roleSent          bool                    // a chunk has said whose message this is
	serverToolUse     *models.ServerToolUsage // grounding usage seen in any chunk so far
}

func newStreamState(model string) *streamState {
	now := time.Now()
	return &streamState{
		model:   model,
		chunkID: fmt.Sprintf("gen-%d", now.UnixNano()),
		created: now.Unix(),
	}
}

// isStreamErrorEvent reports whether an event's data is an upstream error
// object sent in place of a chunk. Decoding finds a top-level error field in
// data joined from several lines or led by whitespace. The prefix check keeps
// an error payload that is not valid JSON from being skipped as a bad chunk.
func isStreamErrorEvent(data string) bool {
	if strings.HasPrefix(strings.TrimSpace(data), `{"error"`) {
		return true
	}
	var resp struct {
		Error json.RawMessage `json:"error"`
	}
	if err := json.Unmarshal([]byte(data), &resp); err != nil {
		return false
	}
	errField := strings.TrimSpace(string(resp.Error))
	return errField != "" && errField != "null"
}

// parseStreamData parses a Gemini SSE data payload and returns a StreamChunk.
func (s *streamState) parseStreamData(data string) (*models.StreamChunk, error) {
	var resp geminiResponse
	if err := json.Unmarshal([]byte(data), &resp); err != nil {
		return nil, err
	}

	chunk := &models.StreamChunk{
		ID:      s.chunkID,
		Object:  "chat.completion.chunk",
		Model:   s.model,
		Created: s.created,
	}

	if resp.UsageMetadata != nil {
		chunk.Usage = resp.UsageMetadata.toUsage(resp.terminal())
	}
	if stu := groundingUsage(resp.Candidates); stu != nil {
		s.serverToolUse = stu
	}
	if s.serverToolUse != nil {
		if chunk.Usage == nil {
			chunk.Usage = &models.Usage{}
		}
		stu := *s.serverToolUse
		chunk.Usage.ServerToolUse = &stu
	}

	attachMedia(&chunk.Usage, &resp, true)
	if chunk.Usage != nil {
		// Each usage report speaks for the stream so far, as its counts do: a
		// reader that keeps the last one alone still learns of an image.
		s.media = models.MergeMediaEvidence(s.media, chunk.Usage.Media)
		chunk.Usage.Media = s.media
	}

	if len(resp.Candidates) > 0 {
		candidate := resp.Candidates[0]
		delta := models.Delta{}

		// Concatenate text across all parts so multi-part chunks don't drop
		// earlier text (previous impl was last-wins, which silently lost
		// content when a chunk held text followed by a function call or image).
		var textBuilder string
		var reasoningBuilder string
		hasText := false
		hasReasoning := false
		for _, part := range candidate.Content.Parts {
			if part.hasData() {
				s.sawPart, s.begun = true, true
			}
			if part.FunctionCall == nil && strings.TrimSpace(part.ThoughtSignature) != "" {
				s.pendingThoughtSig, s.begun = part.ThoughtSignature, true
			}
			if part.Text != "" {
				// Thought summaries (includeThoughts) ride as reasoning_content
				// deltas, mirroring the non-streaming path — keep them out of
				// user-visible content so the FE can render thinking separately.
				if part.Thought && part.FunctionCall == nil {
					reasoningBuilder += part.Text
					hasReasoning = true
				} else {
					textBuilder += part.Text
					hasText = true
				}
			}
			if part.InlineData != nil {
				// delta.Content is *string, so we encode the image as a
				// data-URI placeholder appended to any preceding text.
				dataURI := fmt.Sprintf("![image](data:%s;base64,%s)", part.InlineData.MimeType, part.InlineData.Data)
				textBuilder += dataURI
				hasText = true
			}
			if part.FunctionCall != nil {
				// Smuggle the thoughtSignature through the id like the
				// non-streaming path (translateResponse) — without it,
				// thinking-enabled Gemini 3+ rejects the next turn with
				// "Function call is missing a thought_signature". The id is
				// random for the same reason as there; Index stays the
				// per-stream position clients key chunks by. A part holds one
				// whole call, so each call gets exactly one id.
				sig := part.ThoughtSignature
				if strings.TrimSpace(sig) == "" {
					sig = s.pendingThoughtSig
				}
				s.pendingThoughtSig = ""
				toolCallID := packToolCallID(models.NewToolCallID(), sig)
				delta.ToolCalls = append(delta.ToolCalls, models.ToolCallDelta{
					Index: s.toolCallIdx,
					ID:    toolCallID,
					Type:  "function",
					Function: &models.FunctionCallDelta{
						Name:      part.FunctionCall.Name,
						Arguments: part.FunctionCall.arguments(),
					},
				})
				s.toolCallIdx++
				s.sawToolCall = true
			}
		}
		if hasReasoning {
			reasoning := reasoningBuilder
			delta.ReasoningContent = &reasoning
		}
		if hasText {
			// Emit the content field whenever any text-bearing part was
			// present — even if it accumulated to an empty string — so SDK
			// consumers that check for field presence rather than null get a
			// consistent shape across chunks.
			content := textBuilder
			delta.Content = &content
		}

		sc := models.StreamChoice{
			Index: 0,
			Delta: delta,
		}

		if candidate.FinishReason != "" {
			// Gemini streams the functionCall and the finishReason in separate
			// chunks, so the final chunk often carries no tool call of its own.
			// Map using whether ANY tool call appeared in the stream — otherwise
			// a tool-calling turn closes as "stop" and the caller discards the
			// call (breaking multi-turn agents).
			hasToolCall := s.sawToolCall || len(delta.ToolCalls) > 0
			rawReason := candidate.FinishReason
			reason := mapGeminiFinishReasonWithToolCalls(rawReason, hasToolCall)
			sc.FinishReason = &reason
			sc.NativeFinishReason = &rawReason
			emptyCandidate := !s.sawPart && hasZeroOutputTokens(chunk.Usage)
			logCandidateFinish(s.model, rawReason, reason, emptyCandidate, true)
		}

		chunk.Choices = []models.StreamChoice{sc}
	} else if resp.promptBlocked() {
		rawReason := resp.PromptFeedback.BlockReason
		logPromptBlocked(s.model, rawReason, true)
		// The blocked prompt's only frame finishes the stream, so its usage
		// is metered and the stream closes as a finished, empty answer.
		reason := promptBlockedFinish
		chunk.Choices = []models.StreamChoice{{Index: 0, FinishReason: &reason, NativeFinishReason: &rawReason}}
	}
	// As in OpenAI's own stream, the first delta names the role. A client that
	// builds the message from the deltas has none without it, and its next
	// request sends a message without a role.
	if len(chunk.Choices) > 0 && !s.roleSent {
		chunk.Choices[0].Delta.Role, s.roleSent = "assistant", true
	}

	return chunk, nil
}

// lateUsageWait is how long a stream whose finish came without its token counts goes on for
// them.
var lateUsageWait = time.Second

// leastTimeForUsage is what the limits on a call have to leave it for a wait for its counts.
const leastTimeForUsage = 100 * time.Millisecond

// sendLateUsage sends the usage that follows a finish which did not carry it, as a chunk
// without a choice. The answer is complete by then: nothing else that follows is read, and no
// failure after it is one of the answer. stop ends the upstream call when the wait is over,
// which is at half of the time that the call has left at the latest: a finished answer ends
// as one, not at its time limit.
func sendLateUsage(ctx context.Context, stop func(), scanner *bufio.Scanner, s *streamState, chunks chan<- models.StreamChunk) {
	wait := lateUsageWait
	if left, limited := models.StreamTimeLeft(ctx); limited {
		if left < leastTimeForUsage {
			return
		}
		wait = min(wait, left/2)
	}
	defer time.AfterFunc(wait, stop).Stop()
	for {
		data, err := nextStreamData(scanner)
		if err != nil {
			return
		}
		var late struct {
			UsageMetadata *geminiUsageMetadata `json:"usageMetadata"`
		}
		if data == "" || answer.UnmarshalEvent(ctx, data, &late) != nil || late.UsageMetadata == nil {
			continue
		}
		usage := late.UsageMetadata.toUsage(true) // no output follows a finish
		usage.ServerToolUse, usage.Media = s.serverToolUse, s.media
		select {
		case chunks <- models.StreamChunk{ID: s.chunkID, Object: "chat.completion.chunk", Model: s.model, Created: s.created, Choices: []models.StreamChoice{}, Usage: usage}:
		case <-ctx.Done():
			return
		}
		if usage.HasCompletionTokens() {
			return
		}
	}
}
