package responses

import (
	"context"
	"encoding/json"
	"fmt"
	"sort"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// StreamEventsFromCanonical converts a channel of canonical OpenAI StreamChunks
// into OpenAI Responses API SSE events ("event: <type>\ndata: <json>\n\n") with
// a monotonic sequence_number on every event and item_id/output_index/content_index
// on every delta and done event.
func (t *Translator) StreamEventsFromCanonical(ctx context.Context, rc *models.RequestContext, chunks <-chan models.StreamChunk) (<-chan []byte, <-chan error) {
	eventCh := make(chan []byte, 32)
	errCh := make(chan error, 1)

	// Snapshot rc.Metadata synchronously before spawning the goroutine so the
	// handler's post-stream Metadata writes cannot race with initialization.
	st := newStreamState(rc)

	go func() {
		defer close(errCh)
		defer close(eventCh)

		send := func(eventType string, payload any) bool {
			raw, err := json.Marshal(payload)
			if err != nil {
				select {
				case errCh <- err:
				default:
				}
				return false
			}
			frame := fmt.Appendf(nil, "event: %s\ndata: %s\n\n", eventType, raw)
			select {
			case eventCh <- frame:
				answer.Taken(ctx, eventCh, len(frame))
				return true
			case <-ctx.Done():
				return false
			}
		}

		for {
			select {
			case <-ctx.Done():
				return
			case chunk, ok := <-chunks:
				if !ok {
					if !st.started {
						if !st.emitStart(send) {
							return
						}
					}
					if !st.finish(send) {
						return
					}
					return
				}
				if !st.handleChunk(chunk, send) {
					return
				}
			}
		}
	}()

	return eventCh, errCh
}

type streamToolCall struct {
	itemID      string
	outputIndex int
	callID      string
	name        string
	args        strings.Builder
	closed      bool
}

type completedOutputEntry struct {
	outputIndex int
	item        any
}

type streamState struct {
	respID       string
	model        string
	createdAt    int64
	store        bool
	seq          int
	started      bool
	nextOutIndex int

	// Active reasoning item state
	reasoningOpen     bool
	reasoningItemID   string
	reasoningOutIndex int
	reasoningText     strings.Builder

	// Active message item state
	msgOpen     bool
	msgItemID   string
	msgOutIndex int
	msgText     strings.Builder
	msgRefusal  strings.Builder
	refusalMode bool

	// Active tool calls keyed by canonical ToolCallDelta.Index
	toolOrder []int
	toolCalls map[int]*streamToolCall

	completedOutput []completedOutputEntry
	finishReason    string
	usage           *models.Usage
}

func newStreamState(rc *models.RequestContext) *streamState {
	store := true
	if rc != nil && rc.Metadata["responses_store"] == "false" {
		store = false
	}
	return &streamState{
		respID:    randomID("resp_"),
		createdAt: time.Now().Unix(),
		store:     store,
		toolCalls: make(map[int]*streamToolCall),
	}
}

func (s *streamState) nextSeq() int {
	n := s.seq
	s.seq++
	return n
}

func (s *streamState) snapshotResponse(status string, incomplete *responsesIncompleteDetails, output []any, usage *responsesUsage) responsesResponse {
	if output == nil {
		output = []any{}
	}
	return responsesResponse{
		ID:                s.respID,
		Object:            "response",
		CreatedAt:         s.createdAt,
		Model:             s.model,
		Status:            status,
		IncompleteDetails: incomplete,
		Error:             nil,
		Output:            output,
		Usage:             usage,
		ParallelToolCalls: true,
		Tools:             []any{},
		ToolChoice:        "auto",
		Store:             s.store,
	}
}

func (s *streamState) emitStart(send func(string, any) bool) bool {
	if s.started {
		return true
	}
	s.started = true
	resp := s.snapshotResponse("in_progress", nil, []any{}, nil)
	if !send("response.created", map[string]any{
		"type":            "response.created",
		"sequence_number": s.nextSeq(),
		"response":        resp,
	}) {
		return false
	}
	return send("response.in_progress", map[string]any{
		"type":            "response.in_progress",
		"sequence_number": s.nextSeq(),
		"response":        resp,
	})
}

func (s *streamState) handleChunk(chunk models.StreamChunk, send func(string, any) bool) bool {
	if chunk.Model != "" && s.model == "" {
		s.model = chunk.Model
	}
	if chunk.Created > 0 {
		s.createdAt = chunk.Created
	}
	if chunk.Usage != nil {
		uCopy := *chunk.Usage
		s.usage = &uCopy
	}
	if !s.started {
		if !s.emitStart(send) {
			return false
		}
	}
	if len(chunk.Choices) == 0 {
		return true
	}
	choice := chunk.Choices[0]
	if choice.FinishReason != nil && *choice.FinishReason != "" {
		s.finishReason = *choice.FinishReason
	}
	delta := choice.Delta

	// 1. Reasoning deltas.
	var reasoningDelta string
	if delta.ReasoningContent != nil && *delta.ReasoningContent != "" {
		reasoningDelta = *delta.ReasoningContent
	} else if delta.Reasoning != nil && *delta.Reasoning != "" {
		reasoningDelta = *delta.Reasoning
	}
	if reasoningDelta != "" {
		if !s.closeMessage(send) {
			return false
		}
		if !s.ensureReasoningOpen(send) {
			return false
		}
		s.reasoningText.WriteString(reasoningDelta)
		if !send("response.reasoning_summary_text.delta", map[string]any{
			"type":            "response.reasoning_summary_text.delta",
			"sequence_number": s.nextSeq(),
			"item_id":         s.reasoningItemID,
			"output_index":    s.reasoningOutIndex,
			"summary_index":   0,
			"delta":           reasoningDelta,
		}) {
			return false
		}
	}

	// 2. Text / refusal deltas.
	if delta.Content != nil && *delta.Content != "" {
		if !s.closeReasoning(send) {
			return false
		}
		if !s.ensureMessageOpen(false, send) {
			return false
		}
		s.msgText.WriteString(*delta.Content)
		if !send("response.output_text.delta", map[string]any{
			"type":            "response.output_text.delta",
			"sequence_number": s.nextSeq(),
			"item_id":         s.msgItemID,
			"output_index":    s.msgOutIndex,
			"content_index":   0,
			"delta":           *delta.Content,
		}) {
			return false
		}
	}
	if delta.Refusal != nil && *delta.Refusal != "" {
		if !s.closeReasoning(send) {
			return false
		}
		if !s.ensureMessageOpen(true, send) {
			return false
		}
		s.msgRefusal.WriteString(*delta.Refusal)
		if !send("response.refusal.delta", map[string]any{
			"type":            "response.refusal.delta",
			"sequence_number": s.nextSeq(),
			"item_id":         s.msgItemID,
			"output_index":    s.msgOutIndex,
			"content_index":   0,
			"delta":           *delta.Refusal,
		}) {
			return false
		}
	}

	// 3. Tool call deltas.
	for _, tc := range delta.ToolCalls {
		if !s.closeReasoning(send) || !s.closeMessage(send) {
			return false
		}
		st, exists := s.toolCalls[tc.Index]
		if !exists {
			callID := tc.ID
			if callID == "" {
				callID = models.NewToolCallID()
			}
			var fnName string
			if tc.Function != nil {
				fnName = tc.Function.Name
			}
			st = &streamToolCall{
				itemID:      randomID("fc_"),
				outputIndex: s.nextOutIndex,
				callID:      callID,
				name:        fnName,
			}
			s.nextOutIndex++
			s.toolCalls[tc.Index] = st
			s.toolOrder = append(s.toolOrder, tc.Index)

			if !send("response.output_item.added", map[string]any{
				"type":            "response.output_item.added",
				"sequence_number": s.nextSeq(),
				"output_index":    st.outputIndex,
				"item": responsesFunctionCallItem{
					ID:        st.itemID,
					Type:      "function_call",
					Status:    "in_progress",
					CallID:    st.callID,
					Name:      st.name,
					Arguments: "",
				},
			}) {
				return false
			}
		} else {
			if tc.ID != "" && st.callID == "" {
				st.callID = tc.ID
			}
			if tc.Function != nil && tc.Function.Name != "" && st.name == "" {
				st.name = tc.Function.Name
			}
		}
		if tc.Function != nil && tc.Function.Arguments != "" {
			st.args.WriteString(tc.Function.Arguments)
			if !send("response.function_call_arguments.delta", map[string]any{
				"type":            "response.function_call_arguments.delta",
				"sequence_number": s.nextSeq(),
				"item_id":         st.itemID,
				"output_index":    st.outputIndex,
				"delta":           tc.Function.Arguments,
			}) {
				return false
			}
		}
	}

	return true
}

func (s *streamState) ensureReasoningOpen(send func(string, any) bool) bool {
	if s.reasoningOpen {
		return true
	}
	s.reasoningOpen = true
	s.reasoningItemID = randomID("rs_")
	s.reasoningOutIndex = s.nextOutIndex
	s.nextOutIndex++
	s.reasoningText.Reset()

	if !send("response.output_item.added", map[string]any{
		"type":            "response.output_item.added",
		"sequence_number": s.nextSeq(),
		"output_index":    s.reasoningOutIndex,
		"item": responsesReasoningItem{
			ID:      s.reasoningItemID,
			Type:    "reasoning",
			Status:  "in_progress",
			Summary: []responsesSummaryPart{},
		},
	}) {
		return false
	}
	return send("response.reasoning_summary_part.added", map[string]any{
		"type":            "response.reasoning_summary_part.added",
		"sequence_number": s.nextSeq(),
		"item_id":         s.reasoningItemID,
		"output_index":    s.reasoningOutIndex,
		"summary_index":   0,
		"part":            responsesSummaryPart{Type: "summary_text", Text: ""},
	})
}

func (s *streamState) closeReasoning(send func(string, any) bool) bool {
	if !s.reasoningOpen {
		return true
	}
	s.reasoningOpen = false
	text := s.reasoningText.String()
	part := responsesSummaryPart{Type: "summary_text", Text: text}
	item := responsesReasoningItem{
		ID:      s.reasoningItemID,
		Type:    "reasoning",
		Status:  "completed",
		Summary: []responsesSummaryPart{part},
	}
	if !send("response.reasoning_summary_text.done", map[string]any{
		"type":            "response.reasoning_summary_text.done",
		"sequence_number": s.nextSeq(),
		"item_id":         s.reasoningItemID,
		"output_index":    s.reasoningOutIndex,
		"summary_index":   0,
		"text":            text,
	}) {
		return false
	}
	if !send("response.reasoning_summary_part.done", map[string]any{
		"type":            "response.reasoning_summary_part.done",
		"sequence_number": s.nextSeq(),
		"item_id":         s.reasoningItemID,
		"output_index":    s.reasoningOutIndex,
		"summary_index":   0,
		"part":            part,
	}) {
		return false
	}
	if !send("response.output_item.done", map[string]any{
		"type":            "response.output_item.done",
		"sequence_number": s.nextSeq(),
		"output_index":    s.reasoningOutIndex,
		"item":            item,
	}) {
		return false
	}
	s.completedOutput = append(s.completedOutput, completedOutputEntry{outputIndex: s.reasoningOutIndex, item: item})
	return true
}

func (s *streamState) ensureMessageOpen(refusal bool, send func(string, any) bool) bool {
	if s.msgOpen {
		if s.refusalMode == refusal {
			return true
		}
		if !s.closeMessage(send) {
			return false
		}
	}
	s.msgOpen = true
	s.refusalMode = refusal
	s.msgItemID = randomID("msg_")
	s.msgOutIndex = s.nextOutIndex
	s.nextOutIndex++
	s.msgText.Reset()
	s.msgRefusal.Reset()

	if !send("response.output_item.added", map[string]any{
		"type":            "response.output_item.added",
		"sequence_number": s.nextSeq(),
		"output_index":    s.msgOutIndex,
		"item": responsesMessageItem{
			ID:      s.msgItemID,
			Type:    "message",
			Status:  "in_progress",
			Role:    "assistant",
			Content: []any{},
		},
	}) {
		return false
	}
	var part any = responsesOutputTextPart{Type: "output_text", Text: "", Annotations: json.RawMessage(`[]`)}
	if refusal {
		part = responsesRefusalPart{Type: "refusal", Refusal: ""}
	}
	return send("response.content_part.added", map[string]any{
		"type":            "response.content_part.added",
		"sequence_number": s.nextSeq(),
		"item_id":         s.msgItemID,
		"output_index":    s.msgOutIndex,
		"content_index":   0,
		"part":            part,
	})
}

func (s *streamState) closeMessage(send func(string, any) bool) bool {
	if !s.msgOpen {
		return true
	}
	s.msgOpen = false
	var part any
	if s.refusalMode {
		ref := s.msgRefusal.String()
		part = responsesRefusalPart{Type: "refusal", Refusal: ref}
		if !send("response.refusal.done", map[string]any{
			"type":            "response.refusal.done",
			"sequence_number": s.nextSeq(),
			"item_id":         s.msgItemID,
			"output_index":    s.msgOutIndex,
			"content_index":   0,
			"refusal":         ref,
		}) {
			return false
		}
	} else {
		text := s.msgText.String()
		part = responsesOutputTextPart{Type: "output_text", Text: text, Annotations: json.RawMessage(`[]`)}
		if !send("response.output_text.done", map[string]any{
			"type":            "response.output_text.done",
			"sequence_number": s.nextSeq(),
			"item_id":         s.msgItemID,
			"output_index":    s.msgOutIndex,
			"content_index":   0,
			"text":            text,
		}) {
			return false
		}
	}
	if !send("response.content_part.done", map[string]any{
		"type":            "response.content_part.done",
		"sequence_number": s.nextSeq(),
		"item_id":         s.msgItemID,
		"output_index":    s.msgOutIndex,
		"content_index":   0,
		"part":            part,
	}) {
		return false
	}
	item := responsesMessageItem{
		ID:      s.msgItemID,
		Type:    "message",
		Status:  "completed",
		Role:    "assistant",
		Content: []any{part},
	}
	if !send("response.output_item.done", map[string]any{
		"type":            "response.output_item.done",
		"sequence_number": s.nextSeq(),
		"output_index":    s.msgOutIndex,
		"item":            item,
	}) {
		return false
	}
	s.completedOutput = append(s.completedOutput, completedOutputEntry{outputIndex: s.msgOutIndex, item: item})
	return true
}

func (s *streamState) closeToolCalls(send func(string, any) bool) bool {
	for _, idx := range s.toolOrder {
		tc := s.toolCalls[idx]
		if tc == nil || tc.closed {
			continue
		}
		tc.closed = true
		args := tc.args.String()
		if strings.TrimSpace(args) == "" {
			args = "{}"
		}
		if !send("response.function_call_arguments.done", map[string]any{
			"type":            "response.function_call_arguments.done",
			"sequence_number": s.nextSeq(),
			"item_id":         tc.itemID,
			"output_index":    tc.outputIndex,
			"arguments":       args,
		}) {
			return false
		}
		item := responsesFunctionCallItem{
			ID:        tc.itemID,
			Type:      "function_call",
			Status:    "completed",
			CallID:    tc.callID,
			Name:      tc.name,
			Arguments: args,
		}
		if !send("response.output_item.done", map[string]any{
			"type":            "response.output_item.done",
			"sequence_number": s.nextSeq(),
			"output_index":    tc.outputIndex,
			"item":            item,
		}) {
			return false
		}
		s.completedOutput = append(s.completedOutput, completedOutputEntry{outputIndex: tc.outputIndex, item: item})
	}
	return true
}

func (s *streamState) finish(send func(string, any) bool) bool {
	if !s.closeReasoning(send) || !s.closeMessage(send) || !s.closeToolCalls(send) {
		return false
	}

	status := "completed"
	eventType := "response.completed"
	var incomplete *responsesIncompleteDetails
	switch s.finishReason {
	case "length":
		status = "incomplete"
		eventType = "response.incomplete"
		incomplete = &responsesIncompleteDetails{Reason: "max_output_tokens"}
	case "content_filter":
		status = "incomplete"
		eventType = "response.incomplete"
		incomplete = &responsesIncompleteDetails{Reason: "content_filter"}
	}

	sort.Slice(s.completedOutput, func(i, j int) bool {
		return s.completedOutput[i].outputIndex < s.completedOutput[j].outputIndex
	})
	orderedOutput := make([]any, len(s.completedOutput))
	for i, entry := range s.completedOutput {
		orderedOutput[i] = entry.item
	}

	resp := s.snapshotResponse(status, incomplete, orderedOutput, translateUsage(s.usage))
	return send(eventType, map[string]any{
		"type":            eventType,
		"sequence_number": s.nextSeq(),
		"response":        resp,
	})
}
