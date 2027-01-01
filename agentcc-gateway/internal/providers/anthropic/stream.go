package anthropic

import (
	"encoding/json"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

// streamState tracks accumulated state across stream events.
type streamState struct {
	messageID   string
	model       string
	inputTokens *int
	created     int64

	// cacheReadTokens and cacheWriteTokens are message_start's cache reads
	// and writes, which inputTokens does not count.
	cacheReadTokens  int
	cacheWriteTokens int
	// cacheSplit is message_start's split of the cache writes by lifetime.
	cacheSplit *models.CacheCreation
	// speed and geo are the last ones stated: they set the service tier.
	speed, geo json.RawMessage

	// toolCallIndex tracks the current tool call index for streaming tool calls.
	// Each content_block_start of type "tool_use" increments this.
	toolCallIndex int
	// blockIsToolUse records whether the current content block is a tool_use block,
	// so that input_json_delta events can use the correct index.
	blockIsToolUse bool
	inputs         common.CallInputs
	// currentBlockIndex records the Anthropic content block index for the active block.
	currentBlockIndex int
	// begun is set when the model has begun, if only to think, which gives no chunk.
	begun bool
	// active is set for the current event when it carries non-keepalive model
	// activity (including thinking_delta and signature_delta).
	active bool
	// secrets are the provider's own keys, removed exactly from a stream
	// error's text.
	secrets []string
}

func newStreamState(secrets ...string) *streamState {
	return &streamState{created: time.Now().Unix(), secrets: secrets}
}

// Anthropic stream event types.
type streamEvent struct {
	Type    string          `json:"type"`
	Message json.RawMessage `json:"message,omitempty"`
	Index   int             `json:"index,omitempty"`
	Delta   json.RawMessage `json:"delta,omitempty"`
	Usage   *anthropicUsage `json:"usage,omitempty"`

	ContentBlock json.RawMessage `json:"content_block,omitempty"`
}

type messageStartData struct {
	ID    string          `json:"id"`
	Model string          `json:"model"`
	Usage *anthropicUsage `json:"usage"`
}

type textDelta struct {
	Type string `json:"type"`
	Text string `json:"text"`
}

type deltaTypeOnly struct {
	Type string `json:"type"`
}

func isThinkingBlockDelta(raw json.RawMessage) bool {
	if len(raw) == 0 {
		return false
	}
	var d deltaTypeOnly
	if err := json.Unmarshal(raw, &d); err != nil {
		return false
	}
	return d.Type == "thinking_delta" || d.Type == "signature_delta"
}

type inputJSONDelta struct {
	Type        string `json:"type"`
	PartialJSON string `json:"partial_json"`
}

type messageDeltaData struct {
	StopReason string `json:"stop_reason"`
}

type contentBlockStartData struct {
	Type  string          `json:"type"`
	ID    string          `json:"id,omitempty"`
	Name  string          `json:"name,omitempty"`
	Input json.RawMessage `json:"input,omitempty"`
}

// parseSSELine parses a single SSE data line and returns a StreamChunk if one should be emitted.
// Returns (chunk, done, error).
func (s *streamState) parseSSELine(eventType, data string) (*models.StreamChunk, bool, error) {
	s.active = false
	if data == "" {
		return nil, false, nil
	}

	var event streamEvent
	if err := json.Unmarshal([]byte(data), &event); err != nil {
		return nil, false, err
	}
	if event.Type == "" {
		event.Type = eventType
	}

	if event.Type != "ping" && event.Type != "error" &&
		(strings.HasPrefix(event.Type, "content_block") || isThinkingBlockDelta(event.Delta)) {
		s.begun = true
		s.active = true
	}
	switch event.Type {
	case "message_start":
		return s.handleMessageStart(event)
	case "content_block_start":
		return s.handleContentBlockStart(event)
	case "content_block_delta":
		return s.handleContentBlockDelta(event)
	case "content_block_stop":
		return nil, false, nil
	case "message_delta":
		s.active = true
		return s.handleMessageDelta(event)
	case "message_stop":
		return nil, true, nil
	case "ping":
		return nil, false, nil
	case "error":
		// The upstream failed mid-stream. Returned as an APIError so the read
		// loop ends the stream with it; skipped, the stream would read as a
		// finished one.
		return nil, false, parseStreamError([]byte(data), s.secrets...)
	}

	return nil, false, nil
}

func (s *streamState) handleMessageStart(event streamEvent) (*models.StreamChunk, bool, error) {
	if event.Message == nil {
		return nil, false, nil
	}

	var msg messageStartData
	if err := json.Unmarshal(event.Message, &msg); err != nil {
		return nil, false, nil
	}

	s.messageID = msg.ID
	s.model = msg.Model
	var startUsage *models.Usage
	if msg.Usage != nil {
		s.inputTokens = msg.Usage.InputTokens
		s.cacheReadTokens = msg.Usage.CacheReadInputTokens
		s.cacheWriteTokens = msg.Usage.CacheCreationInputTokens
		s.cacheSplit = msg.Usage.cacheSplit()
		s.speed, s.geo = msg.Usage.Speed, msg.Usage.InferenceGeo
		inputOnly := *msg.Usage
		inputOnly.OutputTokens = nil // message_start is not the final output count.
		startUsage = inputOnly.toUsage()
		startUsage.MarkOutputPending() // output_tokens arrive with message_delta.
	}

	role := "assistant"
	chunk := &models.StreamChunk{
		ID:      s.messageID,
		Usage:   startUsage,
		Object:  "chat.completion.chunk",
		Model:   s.model,
		Created: s.created,
		Choices: []models.StreamChoice{
			{
				Index: 0,
				Delta: models.Delta{
					Role: role,
				},
			},
		},
	}
	return chunk, false, nil
}

func (s *streamState) handleContentBlockStart(event streamEvent) (*models.StreamChunk, bool, error) {
	s.currentBlockIndex = event.Index
	s.blockIsToolUse = false

	if event.ContentBlock == nil {
		return nil, false, nil
	}

	var block contentBlockStartData
	if err := json.Unmarshal(event.ContentBlock, &block); err != nil {
		return nil, false, nil
	}

	if block.Type == "tool_use" {
		s.blockIsToolUse = true
		// Emit a chunk with the tool call ID, type, and function name.
		// The first chunk for a tool call carries id, type, and function.name.
		idx := s.toolCallIndex
		chunk := &models.StreamChunk{
			ID:      s.messageID,
			Object:  "chat.completion.chunk",
			Model:   s.model,
			Created: s.created,
			Choices: []models.StreamChoice{
				{
					Index: 0,
					Delta: models.Delta{
						ToolCalls: []models.ToolCallDelta{
							{
								Index: idx,
								ID:    block.ID,
								Type:  "function",
								Function: &models.FunctionCallDelta{
									Name:      block.Name,
									Arguments: "",
								},
							},
						},
					},
				},
			},
		}
		s.toolCallIndex++
		s.inputs.BeginsWith(block.Input)
		return chunk, false, nil
	}

	// We don't emit a chunk for content_block_start of type "text".
	return nil, false, nil
}

func (s *streamState) handleContentBlockDelta(event streamEvent) (*models.StreamChunk, bool, error) {
	if event.Delta == nil {
		return nil, false, nil
	}

	// Try text_delta.
	var td textDelta
	if err := json.Unmarshal(event.Delta, &td); err == nil && td.Type == "text_delta" {
		content := td.Text
		chunk := &models.StreamChunk{
			ID:      s.messageID,
			Object:  "chat.completion.chunk",
			Model:   s.model,
			Created: s.created,
			Choices: []models.StreamChoice{
				{
					Index: 0,
					Delta: models.Delta{
						Content: &content,
					},
				},
			},
		}
		return chunk, false, nil
	}

	// Try input_json_delta (tool use arguments streaming).
	var ijd inputJSONDelta
	if err := json.Unmarshal(event.Delta, &ijd); err == nil && ijd.Type == "input_json_delta" {
		// Only a client tool_use block streams arguments the caller must act
		// on. A server_tool_use block streams its own input the same way — the
		// web search query — and Anthropic has already run it. Forwarding that
		// as tool-call arguments either invents a nameless tool call the caller
		// never saw start, or appends the query onto a real tool call still in
		// flight and corrupts its arguments into invalid JSON.
		if !s.blockIsToolUse {
			return nil, false, nil
		}
		// Use the tracked tool call index (0-based among tool_use blocks),
		// not the Anthropic content block index which counts all block types.
		tcIdx := s.toolCallIndex - 1
		if tcIdx < 0 {
			tcIdx = 0
		}
		s.inputs.Reads(tcIdx, ijd.PartialJSON)
		chunk := &models.StreamChunk{
			ID:      s.messageID,
			Object:  "chat.completion.chunk",
			Model:   s.model,
			Created: s.created,
			Choices: []models.StreamChoice{
				{
					Index: 0,
					Delta: models.Delta{
						ToolCalls: []models.ToolCallDelta{
							{
								Index: tcIdx,
								Function: &models.FunctionCallDelta{
									Arguments: ijd.PartialJSON,
								},
							},
						},
					},
				},
			},
		}
		return chunk, false, nil
	}

	return nil, false, nil
}

func (s *streamState) handleMessageDelta(event streamEvent) (*models.StreamChunk, bool, error) {
	if event.Delta == nil {
		return nil, false, nil
	}

	var delta messageDeltaData
	if err := json.Unmarshal(event.Delta, &delta); err != nil {
		return nil, false, nil
	}

	finishReason := mapStopReason(delta.StopReason)

	chunk := &models.StreamChunk{
		ID:      s.messageID,
		Object:  "chat.completion.chunk",
		Model:   s.model,
		Created: s.created,
		Choices: []models.StreamChoice{
			{
				Index:        0,
				Delta:        models.Delta{ToolCalls: s.inputs.Empty(finishReason)},
				FinishReason: &finishReason,
			},
		},
	}

	// Include usage if available. message_delta carries the output count;
	// newer streams repeat the input counts there too. Every count is
	// cumulative, so the larger of message_start's and message_delta's wins.
	if event.Usage != nil {
		s.speed, s.geo = models.LaterText(s.speed, event.Usage.Speed), models.LaterText(s.geo, event.Usage.InferenceGeo)
		u := anthropicUsage{
			InputTokens:              models.MaxTokenCount(s.inputTokens, event.Usage.InputTokens),
			CacheReadInputTokens:     max(s.cacheReadTokens, event.Usage.CacheReadInputTokens),
			CacheCreationInputTokens: max(s.cacheWriteTokens, event.Usage.CacheCreationInputTokens),
			OutputTokens:             event.Usage.OutputTokens,
			ServerToolUse:            event.Usage.ServerToolUse,
			Speed:                    s.speed,
			InferenceGeo:             s.geo,
		}
		chunk.Usage = u.toUsage()
		chunk.Usage.CacheCreation = largerSplit(s.cacheSplit, event.Usage.cacheSplit())
	}

	return chunk, false, nil
}

// largerSplit is the split that covers more cache writes: the counts are
// cumulative, like the others of a stream. Writes that a stream adds without
// a split are priced as 5-minute writes.
func largerSplit(start, end *models.CacheCreation) *models.CacheCreation {
	if end == nil || (start != nil && start.FiveMinuteTokens+start.OneHourTokens > end.FiveMinuteTokens+end.OneHourTokens) {
		return start
	}
	return end
}

// parseSSELines processes raw SSE lines from the stream.
// It extracts event type and data, then delegates to parseSSELine.
func parseSSELines(lines []string, state *streamState) ([]*models.StreamChunk, bool, error) {
	var chunks []*models.StreamChunk
	var currentEvent string
	var currentData string

	for _, line := range lines {
		line = strings.TrimSpace(line)

		if line == "" {
			// Empty line = end of event.
			if currentData != "" {
				chunk, done, err := state.parseSSELine(currentEvent, currentData)
				if err != nil {
					return chunks, false, err
				}
				if chunk != nil {
					chunks = append(chunks, chunk)
				}
				if done {
					return chunks, true, nil
				}
			}
			currentEvent = ""
			currentData = ""
			continue
		}

		if rawEvent, ok := strings.CutPrefix(line, "event:"); ok {
			currentEvent = strings.TrimSpace(rawEvent)
		} else if rawData, ok := strings.CutPrefix(line, "data:"); ok {
			currentData = strings.TrimSpace(rawData)
		}
	}

	// Process any remaining data.
	if currentData != "" {
		chunk, done, err := state.parseSSELine(currentEvent, currentData)
		if err != nil {
			return chunks, false, err
		}
		if chunk != nil {
			chunks = append(chunks, chunk)
		}
		if done {
			return chunks, true, nil
		}
	}

	return chunks, false, nil
}
