package anthropicfmt

import (
	"io"
	"strings"
	"testing"
	"testing/iotest"

	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

func scanStream(t *testing.T, r io.Reader) *StreamUsageScanner {
	t.Helper()
	var s StreamUsageScanner
	events := streaming.NewEventReader(r)
	for {
		event, err := events.Next()
		s.Observe(event.Data())
		if err == io.EOF {
			return &s
		}
		if err != nil {
			t.Fatal(err)
		}
	}
}

func TestStreamUsageScanner(t *testing.T) {
	const head = `event: message_start
data: {"type":"message_start","message":{"id":"msg_1","model":"claude-3-5-sonnet",
data: "usage":{"input_tokens":41,"cache_creation_input_tokens":10,"cache_read_input_tokens":7,"output_tokens":1}}}

`
	const tail = `event: message_delta
data: {"type":"message_delta","usage":{"input_tokens":0,"output_tokens":87}}

event: message_stop
data: {"type":"message_stop"}

`
	filler := "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"delta\":{\"text\":\"" + strings.Repeat("x", 17000) + "\"}}\n\n"
	s := scanStream(t, iotest.OneByteReader(strings.NewReader(head + filler + tail)))
	u, ok := s.Usage()
	if !ok || !s.Finished() || s.Model() != "claude-3-5-sonnet" || u.PromptTokens != 17 || u.CachedTokens() != 7 || u.CompletionTokens != 87 {
		t.Fatalf("model=%q finished=%v usage=%+v present=%v", s.Model(), s.Finished(), u, ok)
	}
}

func TestStreamUsageScannerNoUsage(t *testing.T) {
	s := scanStream(t, strings.NewReader("event: ping\ndata: {\"type\":\"ping\"}\n\ndata: not-json\ndata: {broken\n\n"))
	if _, ok := s.Usage(); ok {
		t.Error("reported usage for a stream that carried none")
	}
}
