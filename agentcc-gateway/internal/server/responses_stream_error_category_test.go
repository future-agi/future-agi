package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/plugins/logging"
)

func TestResponsesFailedEventIsLoggedAsProviderError(t *testing.T) {
	const failed = "event: response.failed\ndata: {\"type\":\"response.failed\",\"response\":{\"status\":\"failed\",\"error\":{\"message\":\"upstream failed\"}}}\n\n"
	stream := b3ResponsesUpstream().head + failed
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasSuffix(r.URL.Path, "/responses") {
			io.WriteString(w, `{"data":[]}`)
			return
		}
		_, _ = io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, stream)
	}))
	t.Cleanup(upstream.Close)

	sink := startR7LogSink(t)
	logger := logging.New(config.RequestLoggingConfig{Enabled: true}, nil)
	logger.SetFlusher(logging.NewLogFlusher(sink.URL, "", time.Hour, 100))
	t.Cleanup(logger.Close)
	gateway := streamingGateway(t, upstream.URL, logger)

	resp, body := postStream(t, gateway, b3ResponsesRoute, nil)
	if resp.StatusCode != http.StatusOK || body != stream {
		t.Fatalf("client got status %d and body %q, want 200 and the unchanged stream", resp.StatusCode, body)
	}
	logger.Close()

	sink.mu.Lock()
	defer sink.mu.Unlock()
	if len(sink.entries) != 1 {
		t.Fatalf("got %d request logs, want 1", len(sink.entries))
	}
	row := sink.entries[0]
	if got := row["status_code"]; got != float64(http.StatusBadGateway) {
		t.Errorf("logged status = %v, want 502", got)
	}
	if got := row["error_category"]; got != "provider" {
		t.Errorf("logged error category = %v, want provider", got)
	}
	if got := row["error_source"]; got != "provider" {
		t.Errorf("logged error source = %v, want provider", got)
	}
}
