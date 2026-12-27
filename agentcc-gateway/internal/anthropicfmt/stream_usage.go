package anthropicfmt

import (
	"bytes"
	"encoding/json"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// An Anthropic stream carries its counts at the two ends — input in
// message_start, output in message_delta — so both ends are enough, and
// buffering whole responses to bill them would not be.
const maxUsageScanBytes = 16 << 10

// StreamUsageScanner collects token counts from a relayed SSE stream without
// buffering it. Priced at zero, a stream would be logged as if that were its
// real cost — worse than not billing it.
type StreamUsageScanner struct {
	head    []byte
	tail    []byte
	sawHead bool
}

// Write feeds a relayed chunk in. An unparseable stream yields no usage, which
// the caller can tell apart from a genuine zero.
func (s *StreamUsageScanner) Write(chunk []byte) {
	if !s.sawHead {
		room := maxUsageScanBytes - len(s.head)
		if room > 0 {
			if len(chunk) < room {
				room = len(chunk)
			}
			s.head = append(s.head, chunk[:room]...)
		}
		if len(s.head) >= maxUsageScanBytes {
			s.sawHead = true
		}
	}

	// The rest of a large event would stay in the memory behind the tail.
	s.tail = append(s.tail, chunk[max(len(chunk)-maxUsageScanBytes, 0):]...)
	if len(s.tail) > maxUsageScanBytes {
		s.tail = s.tail[len(s.tail)-maxUsageScanBytes:]
	}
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

// Usage returns the counts seen. input_tokens comes from the first usage object
// and output_tokens from the last: Anthropic states input once, then revises
// output as the message grows.
func (s *StreamUsageScanner) Usage() (inputTokens, outputTokens int, ok bool) {
	if in, found := firstUsageField(s.head, "input_tokens"); found {
		inputTokens, ok = in, true
	}
	if out, found := lastUsageField(s.tail, "output_tokens"); found {
		outputTokens, ok = out, true
	}
	return inputTokens, outputTokens, ok
}

// Finished reports whether the stream reached message_delta, which carries the
// final output_tokens. Before it, output_tokens is message_start's placeholder.
func (s *StreamUsageScanner) Finished() bool {
	for _, data := range sseDataLines(s.tail) {
		var ev struct {
			Type string `json:"type"`
		}
		if json.Unmarshal(data, &ev) == nil && ev.Type == "message_delta" {
			return true
		}
	}
	return false
}

// Model returns the model from message_start, if still in the retained head.
func (s *StreamUsageScanner) Model() string {
	for _, data := range sseDataLines(s.head) {
		var ev struct {
			Message struct {
				Model string `json:"model"`
			} `json:"message"`
		}
		if err := json.Unmarshal(data, &ev); err == nil && ev.Message.Model != "" {
			return ev.Message.Model
		}
	}
	return ""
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

func firstUsageField(buf []byte, field string) (int, bool) {
	for _, data := range sseDataLines(buf) {
		if v, ok := usageField(data, field); ok {
			return v, true
		}
	}
	return 0, false
}

func lastUsageField(buf []byte, field string) (int, bool) {
	lines := sseDataLines(buf)
	for i := len(lines) - 1; i >= 0; i-- {
		if v, ok := usageField(lines[i], field); ok {
			return v, true
		}
	}
	return 0, false
}

func usageField(data []byte, field string) (int, bool) {
	var ev usageEvent
	if err := json.Unmarshal(data, &ev); err != nil {
		return 0, false
	}
	for _, candidate := range []usageFields{ev.Usage, ev.Message.Usage} {
		var v *int
		switch field {
		case "input_tokens":
			v = candidate.InputTokens
		case "output_tokens":
			v = candidate.OutputTokens
		case "cache_read_input_tokens":
			v = candidate.CacheReadInputTokens
		case "cache_creation_input_tokens":
			v = candidate.CacheCreationInputTokens
		}
		if v != nil {
			return *v, true
		}
	}
	return 0, false
}

func firstCacheCreation(buf []byte) *models.CacheCreation {
	for _, data := range sseDataLines(buf) {
		if split := cacheCreationField(data); split != nil {
			return split
		}
	}
	return nil
}

func lastCacheCreation(buf []byte) *models.CacheCreation {
	lines := sseDataLines(buf)
	for i := len(lines) - 1; i >= 0; i-- {
		if split := cacheCreationField(lines[i]); split != nil {
			return split
		}
	}
	return nil
}

func cacheCreationField(data []byte) *models.CacheCreation {
	var ev usageEvent
	if err := json.Unmarshal(data, &ev); err != nil {
		return nil
	}
	for _, candidate := range []usageFields{ev.Usage, ev.Message.Usage} {
		if candidate.CacheCreation != nil {
			return candidate.CacheCreation
		}
	}
	return nil
}

// A retained window starts mid-stream, so a partial line at either edge is
// expected and is dropped by the JSON parse.
func sseDataLines(buf []byte) [][]byte {
	var out [][]byte
	for _, line := range bytes.Split(buf, []byte("\n")) {
		line = bytes.TrimSpace(line)
		if !bytes.HasPrefix(line, []byte("data:")) {
			continue
		}
		payload := bytes.TrimSpace(line[len("data:"):])
		if len(payload) > 0 && payload[0] == '{' {
			out = append(out, payload)
		}
	}
	return out
}
