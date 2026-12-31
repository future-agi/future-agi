package anthropicfmt

import (
	"bytes"
	"encoding/json"
	"iter"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// StreamUsageScanner collects token counts from a relayed SSE stream without
// buffering it. Priced at zero, a stream would be logged as if that were its
// real cost — worse than not billing it.
//
// Anthropic states the input once, in message_start, and then revises the output as the
// message grows: the first input count is kept, and the last of each other field.
type StreamUsageScanner struct {
	model    string
	input    *int
	last     usageFields // without InputTokens
	finished bool
}

// Write feeds one relayed event in, whole or as far as it arrived. The counts are read
// here and kept as numbers, never the event. An unparseable stream yields no usage, which
// the caller can tell apart from a genuine zero. It reports whether the event is a
// message_delta that states how much output there is up to here.
func (s *StreamUsageScanner) Write(event []byte) (statesOutput bool) {
	// Quotes inside a JSON text are escaped, so a word in a longer text does not match.
	unnamed := s.model == "" && bytes.Contains(event, []byte(`"model"`))
	if !unnamed && !bytes.Contains(event, []byte(`"usage"`)) && !bytes.Contains(event, []byte(`"message_delta"`)) {
		return false // most events are text
	}
	for data := range sseDataLines(event) {
		if s.model == "" {
			s.model = messageModel(data)
		}
		var ev usageEvent
		if json.Unmarshal(data, &ev) == nil {
			s.keep(ev)
			output := later(ev.Message.Usage.OutputTokens, ev.Usage.OutputTokens)
			statesOutput = statesOutput || output != nil && *output >= 0 && eventType(data) == "message_delta"
		}
	}
	s.finished = s.finished || statesOutput
	return statesOutput
}

// keep takes over what ev states. When both of its usage objects have a field, the
// outer one counts.
func (s *StreamUsageScanner) keep(ev usageEvent) {
	for _, u := range []usageFields{ev.Message.Usage, ev.Usage} {
		s.last.OutputTokens = later(s.last.OutputTokens, u.OutputTokens)
		s.last.CacheReadInputTokens = later(s.last.CacheReadInputTokens, u.CacheReadInputTokens)
		s.last.CacheCreationInputTokens = later(s.last.CacheCreationInputTokens, u.CacheCreationInputTokens)
		s.last.CacheCreation = later(s.last.CacheCreation, u.CacheCreation)
		s.last.Speed = models.LaterText(s.last.Speed, u.Speed)
		s.last.InferenceGeo = models.LaterText(s.last.InferenceGeo, u.InferenceGeo)
	}
	if s.input == nil {
		s.input = later(ev.Message.Usage.InputTokens, ev.Usage.InputTokens)
	}
}

// later is what the later statement of a field says, or the earlier one without it.
func later[T any](earlier, stated *T) *T {
	if stated == nil {
		return earlier
	}
	return stated
}

// Observe consumes the joined data payload of one SSE event.
func (s *StreamUsageScanner) Observe(data []byte) {
	if len(data) == 0 {
		return
	}
	frame := make([]byte, 0, len(data)+8)
	frame = append(frame, "data: "...)
	frame = append(frame, data...)
	frame = append(frame, '\n', '\n')
	s.Write(frame)
}

// Finished reports whether a message_delta stated output_tokens. Before it, output_tokens is
// message_start's placeholder.
func (s *StreamUsageScanner) Finished() bool { return s.finished }

// Model returns the model from message_start.
func (s *StreamUsageScanner) Model() string { return s.model }

func messageModel(data []byte) string {
	var ev struct {
		Message struct {
			Model string `json:"model"`
		} `json:"message"`
	}
	if json.Unmarshal(data, &ev) != nil {
		return ""
	}
	return ev.Message.Model
}

func eventType(data []byte) string {
	var ev struct {
		Type string `json:"type"`
	}
	if json.Unmarshal(data, &ev) != nil {
		return ""
	}
	return ev.Type
}

// usage is nested one level deeper on message_start than on message_delta.
type usageFields struct {
	InputTokens              *int                  `json:"input_tokens"`
	OutputTokens             *int                  `json:"output_tokens"`
	CacheReadInputTokens     *int                  `json:"cache_read_input_tokens"`
	CacheCreationInputTokens *int                  `json:"cache_creation_input_tokens"`
	CacheCreation            *models.CacheCreation `json:"cache_creation"`
	Speed                    json.RawMessage       `json:"speed"`
	InferenceGeo             json.RawMessage       `json:"inference_geo"`
}

type usageEvent struct {
	Usage   usageFields `json:"usage"`
	Message struct {
		Usage usageFields `json:"usage"`
	} `json:"message"`
}

// sseDataLines yields the JSON objects of an event, one for each data line that has one.
// A line that the stream broke off is dropped by the JSON parse.
func sseDataLines(event []byte) iter.Seq[[]byte] {
	return func(yield func([]byte) bool) {
		for line := range bytes.Lines(event) {
			data, ok := bytes.CutPrefix(bytes.TrimSpace(line), []byte("data:"))
			if data = bytes.TrimSpace(data); ok && len(data) > 0 && data[0] == '{' && !yield(data) {
				return
			}
		}
	}
}
