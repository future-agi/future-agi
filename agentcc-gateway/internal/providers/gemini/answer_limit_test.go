package gemini

import (
	"context"
	"fmt"
	"io"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

func TestVertexStopsAnAnswerOfTooManyEntries(t *testing.T) {
	tooMany := `{"unknown":[` + strings.Repeat("1,", 510_000) + `1]}`
	for _, model := range []string{"vertex_ai/claude-haiku-4-5@20251001", "vertex_ai/mistralai/codestral-2", "vertex_ai/gemini-3.8-flash"} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%v", model, stream), func(t *testing.T) {
				var err error
				if stream {
					p := vertexProvider(t, vertexHost, &upstream{body: "data: " + tooMany + "\n\n"})
					chunks, errs := p.StreamChatCompletion(context.Background(), ask(model))
					for range chunks {
					}
					err = <-errs
				} else {
					p := vertexProvider(t, vertexHost, &upstream{body: tooMany})
					_, err = p.ChatCompletion(context.Background(), ask(model))
				}
				if err == nil || !strings.Contains(err.Error(), "more entries than the gateway reads") {
					t.Errorf("got %v", err)
				}
			})
		}
	}
}

func TestAPartnerEventOfTooManyEntriesIsNotLookedInto(t *testing.T) {
	event := `data: {"error":{"a":1},"x":[` + strings.Repeat("1,", 600_000) + "1]}\n\n"
	p := &partnerEvents{events: streaming.NewEventReader(strings.NewReader(event)), refused: func([]byte) bool {
		t.Error("looked into")
		return false
	}}
	if _, err := io.Copy(io.Discard, p); err == nil {
		t.Error("no error")
	}
}

// The search reads piece by piece, so it finds the token in an answer that is cut, too.
func TestTheTokenIsFoundInAnAnswerThatIsCut(t *testing.T) {
	for raw, want := range map[string]bool{
		`{"a":[1,{"b":"x the\u002dtoken y"}]}`:    true,
		`{"a":[1,{"the\u002dtoken":null}]}`:       true,
		`{"a":[1,{"b":"x the\u002dtoken y"},{"c"`: true,
		`{"a":[1,{"b":"another token"}]}`:         false,
		`{"a":[1,{"b":"another token"},{"c"`:      false,
	} {
		if got := jsonContainsSecret([]byte(raw), []string{"the-token"}); got != want {
			t.Errorf("%s: %v", raw, got)
		}
	}
}
