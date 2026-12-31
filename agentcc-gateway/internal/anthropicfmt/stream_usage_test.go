package anthropicfmt

import (
	"strings"
	"testing"
)

// A real Anthropic stream: input tokens stated once in message_start, output
// revised upward until message_delta.
const anthropicStream = `event: message_start
data: {"type":"message_start","message":{"id":"msg_1","model":"claude-3-5-sonnet","usage":{"input_tokens":41,"output_tokens":1}}}

event: content_block_delta
data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"hi"}}

event: message_delta
data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":87}}

event: message_stop
data: {"type":"message_stop"}
`

func TestStreamUsageScanner(t *testing.T) {
	var s StreamUsageScanner
	s.Write([]byte(anthropicStream))

	// The input is from message_start, the output from message_delta and not message_start's 1.
	if u := s.UsageEvidence(); u == nil || u.PromptTokens != 41 || u.CompletionTokens != 87 {
		t.Errorf("usage = %+v, want 41 and 87", u)
	}
	if got := s.Model(); got != "claude-3-5-sonnet" {
		t.Errorf("model = %q, want claude-3-5-sonnet", got)
	}
}

// The last counts stay as they are, whatever comes after them.
func TestStreamUsageScannerKeepsTheLastCounts(t *testing.T) {
	text := func(size int) string {
		return "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"delta\":{\"text\":\"" + strings.Repeat("x", size)
	}
	for name, after := range map[string][]string{
		"many small events":             strings.SplitAfter(strings.Repeat(text(200)+"\"}}\n\n", 200), "\n\n"),
		"a large event":                 {text(40<<10) + "\"}}\n\n"},
		"a large event without its end": {text(40 << 10)},
		"counts that are not complete":  {"event: message_delta\ndata: {\"type\":\"message_delta\",\"usage\":{\"output_tokens\":9"},
		"an event that is no JSON":      {"data: \"usage\" {broken\n\n"},
		"empty counts":                  {"event: message_delta\ndata: {\"type\":\"message_delta\",\"usage\":{}}\n\n"},
	} {
		t.Run(name, func(t *testing.T) {
			var s StreamUsageScanner
			for _, event := range append(strings.SplitAfter(anthropicStream, "\n\n"), after...) {
				s.Write([]byte(event))
			}
			if u := s.UsageEvidence(); u == nil || u.PromptTokens != 41 || u.CompletionTokens != 87 || !s.Finished() || s.Model() != "claude-3-5-sonnet" {
				t.Errorf("usage = %+v of %q, finished %t, want 41 and 87 of claude-3-5-sonnet", u, s.Model(), s.Finished())
			}
		})
	}
}

// The counts of large events are read, too: the first input, and the last of each other field.
func TestStreamUsageScannerReadsLargeEvents(t *testing.T) {
	pad := `"pad":"` + strings.Repeat("x", 40<<10) + `",`
	var s StreamUsageScanner
	s.Write([]byte(`data: {"type":"message_start","message":{` + pad + `"model":"claude-sonnet-5","usage":{"input_tokens":41,"output_tokens":1,"cache_read_input_tokens":5,"speed":"fast"}}}` + "\n\n"))
	if s.Finished() {
		t.Error("finished at message_start")
	}
	s.Write([]byte(`data: {"type":"message_delta",` + pad + `"usage":{"input_tokens":50,"output_tokens":87,"cache_read_input_tokens":7,"cache_creation_input_tokens":2}}` + "\n\n"))
	u := s.UsageEvidence()
	if u == nil || u.PromptTokens != 41+7+2 || u.CompletionTokens != 87 || u.PromptDetails.CachedTokens != 7 || u.PromptDetails.CacheWriteTokens != 2 ||
		u.ServiceTier != "fast" || !s.Finished() || s.Model() != "claude-sonnet-5" {
		t.Errorf("usage = %+v of %q, finished %t, want 41 of input, 7 cached, 2 written, 87 of output, tier fast", u, s.Model(), s.Finished())
	}
}

func TestStreamUsageScannerNoUsage(t *testing.T) {
	var s StreamUsageScanner
	s.Write([]byte("event: ping\ndata: {\"type\":\"ping\"}\n\n"))

	if u := s.UsageEvidence(); u != nil {
		t.Errorf("reported %+v for a stream that carried none — cost must skip, not bill zero", u)
	}
}

func TestStreamUsageScannerIgnoresGarbage(t *testing.T) {
	var s StreamUsageScanner
	s.Write([]byte("data: not-json\ndata: {broken\n\n"))

	if u := s.UsageEvidence(); u != nil {
		t.Errorf("parsed %+v out of unparseable data", u)
	}
}
