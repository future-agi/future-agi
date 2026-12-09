package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

// b3GenAIUsageCutUpstream serves a native GenAI stream: the head event, then
// rest, then a cut connection.
func b3GenAIUsageCutUpstream(t *testing.T, rest func(w io.Writer)) *httptest.Server {
	t.Helper()
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, ":streamGenerateContent") {
			io.WriteString(w, `{"data":[]}`) // the startup connectivity check
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		w.WriteHeader(http.StatusOK)
		io.WriteString(w, b3GenAIUpstreamFor(b3GenAINativeRoute).head)
		w.(http.Flusher).Flush()
		rest(w)
		w.(http.Flusher).Flush()
		conn, _, err := http.NewResponseController(w).Hijack()
		if err != nil {
			t.Errorf("hijack: %v", err)
			return
		}
		conn.Close()
	}))
	t.Cleanup(ts.Close)
	return ts
}

// A stream cut after its usage line but before the blank line that ends the
// event still prices the tokens that line reported: they were spent. The
// cut-off event itself is not forwarded, and the stream ends with an error.
func TestB3GenAIStreamCutAfterTheUsageLineIsStillPriced(t *testing.T) {
	tail := b3GenAIUpstreamFor(b3GenAINativeRoute).tail
	usageLine := strings.TrimSuffix(tail, "\n") // the data line, without the blank line after it
	upstream := b3GenAIUsageCutUpstream(t, func(w io.Writer) { io.WriteString(w, usageLine) })
	capture := &b3GenAICapturePlugin{}
	gateway := b3GenAIGateway(t, upstream.URL, capture)

	_, body := b3GenAIPost(t, gateway, b3GenAINativeRoute, nil)

	b3GenAIStreamError(t, body)
	if strings.Contains(body, `"text":"!"`) {
		t.Errorf("the cut-off event was forwarded:\n%s", body)
	}
	if got := capture.status.Load(); got < http.StatusBadGateway {
		t.Errorf("request recorded as %d, want an upstream failure", got)
	}
	usage := capture.usage.Load()
	if usage == nil {
		t.Fatal("the usage the cut-off event reported was not priced: usage=<nil>")
	}
	if usage.PromptTokens != 4 || usage.CompletionTokens != 2 || usage.TotalTokens != 6 {
		t.Errorf("usage = %d/%d/%d, want 4/2/6", usage.PromptTokens, usage.CompletionTokens, usage.TotalTokens)
	}
}

// An upstream event larger than streaming.MaxEventBytes ends the native
// relay with an error chunk: the oversized event is not forwarded, in part
// or whole, and the request is recorded as an upstream failure.
func TestB3GenAINativeRelayEndsAnEventLargerThanTheBound(t *testing.T) {
	upstream := b3GenAIUsageCutUpstream(t, func(w io.Writer) {
		io.WriteString(w, `data: {"candidates":[{"content":{"role":"model","parts":[{"text":"`)
		chunk := strings.Repeat("x", 1<<20)
		for written := 0; written <= streaming.MaxEventBytes; written += len(chunk) {
			if _, err := io.WriteString(w, chunk); err != nil {
				return // the gateway gave up on the event
			}
		}
	})
	capture := &b3GenAICapturePlugin{}
	gateway := b3GenAIGateway(t, upstream.URL, capture)

	_, body := b3GenAIPost(t, gateway, b3GenAINativeRoute, nil)

	if len(body) > 64*1024 {
		t.Errorf("relayed %d bytes: the oversized event was forwarded", len(body))
		body = body[len(body)-4096:]
	}
	b3GenAIStreamError(t, body)
	if got := capture.status.Load(); got < http.StatusBadGateway {
		t.Errorf("request recorded as %d, want an upstream failure", got)
	}
}
