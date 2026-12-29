package server

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

func messagesText(text string) string {
	return "event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"" + text + "\"}}\n\n"
}

// relayMessages relays stream with the handler of POST /v1/messages. It returns what the
// client gets, what the request is priced on, and the answer that the checks read.
func relayMessages(t testing.TB, stream string, readers models.AnswerReaders) (body, tokens, estimated, text string, firstToken bool) {
	t.Helper()
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Provider, rc.Model, rc.IsStream = "native", "claude-sonnet-5-5", true
	rc.Flags.AnswerReaders = readers
	seen := &ttftObserver{}
	h := &Handlers{engine: pipeline.NewEngine(seen)}
	w := httptest.NewRecorder()
	h.handleAnthropicStream(context.Background(), w, rc, upstreamErrorProvider{status: http.StatusOK, body: stream}, anthropicView(`{"model":"claude-sonnet-5-5","max_tokens":9,"stream":true,"messages":[{"role":"user","content":"hi"}]}`), nil)
	if rc.Response != nil && len(rc.Response.Choices) > 0 {
		text = string(rc.Response.Choices[0].Message.Content)
	}
	_, _, firstToken = seen.seen()
	return w.Body.String(), rc.Metadata["output_tokens"], rc.Metadata["usage_estimated"], text, firstToken
}

// A stream of text deltas in their usual form gives the client, the price and the checks the
// same as one whose text deltas are written in another way.
func TestAStreamOfTextDeltasIsRelayedAsOneInAnotherForm(t *testing.T) {
	head := b3AnthUpstreamStreams["/messages"].head
	usual := messagesText("Hello, ") + messagesText(`\"you\" at https://user:s3cr3t-pass@host.example/`) + messagesText("é日🙂")
	other := strings.ReplaceAll(usual, "data: {", "data:{")
	for name, tail := range map[string]string{
		"to its end": "event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":21}}\n\n" +
			"event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n",
		"cut": "",
	} {
		t.Run(name, func(t *testing.T) {
			body, tokens, estimated, text, first := relayMessages(t, head+usual+tail, models.AnswerReadByRules)
			otherBody, otherTokens, otherEstimated, otherText, otherFirst := relayMessages(t, head+other+tail, models.AnswerReadByRules)
			if !strings.HasPrefix(body, head+usual+tail) || strings.ReplaceAll(body, "data: {", "data:{") != strings.ReplaceAll(otherBody, "data: {", "data:{") {
				t.Errorf("the client gets %q\nand of the other form %q", body, otherBody)
			}
			if tokens != otherTokens || estimated != otherEstimated || text != otherText || first != otherFirst {
				t.Errorf("tokens %s %s, answer %q, first token %t\nof the other form %s %s, %q, %t",
					tokens, estimated, text, first, otherTokens, otherEstimated, otherText, otherFirst)
			}
			if tokens == "" || !first || !strings.Contains(text, "Hello") {
				t.Errorf("tokens %q, first token %t, answer %q", tokens, first, text)
			}
		})
	}
}

func BenchmarkRelayMessages(b *testing.B) {
	head, tail := b3AnthUpstreamStreams["/messages"].head, b3AnthUpstreamStreams["/messages"].tail
	for name, text := range map[string]string{"20B": strings.Repeat("a", 20), "1KB": strings.Repeat("a", 1<<10), "100KB": strings.Repeat("a", 100<<10), "1MB": strings.Repeat("a", 1<<20-200)} {
		b.Run(name, func(b *testing.B) {
			event := messagesText(text)
			stream := head + strings.Repeat(event, min(5000, 8<<20/len(event))) + tail
			b.SetBytes(int64(len(stream)))
			b.ReportAllocs()
			for b.Loop() {
				relayMessages(b, stream, 0)
			}
		})
	}
}
