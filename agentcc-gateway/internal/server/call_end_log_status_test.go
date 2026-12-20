package server

import (
	"context"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/plugins/logging"
)

// TestNonStreamClientCancelIsLogged499: a client that goes away while a
// non-streamed call is in flight is logged as 499 client_cancelled, not as
// the gateway's 502 account of the broken call.
func TestNonStreamClientCancelIsLogged499(t *testing.T) {
	sink := startR7LogSink(t)
	logger := logging.New(config.RequestLoggingConfig{Enabled: true}, nil)
	logger.SetFlusher(logging.NewLogFlusher(sink.URL, "", time.Hour, 100))
	t.Cleanup(logger.Close)
	ends := &callEndProbe{}
	g := newManagedTestGatewayWith(t, managedOptIn(), managedGatewayOptions{
		extraPlugins: []pipeline.Plugin{ends, logger},
	})
	g.ledger.SetMicros("org-m", auth.USDToMicros(1))
	_, dispatched := atHoldHangingUpstream(g, g.managed, false)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go cancelOnDispatch(dispatched, cancel)

	atHoldChat(ctx, g, chatBody("anthropic/claude-sonnet-5.5"), nil)
	if got := ends.one(t); got != "client_cancelled" {
		t.Fatalf("call_end = %q, want client_cancelled", got)
	}
	logger.Close()

	sink.mu.Lock()
	defer sink.mu.Unlock()
	if len(sink.entries) != 1 {
		t.Fatalf("got %d request logs, want 1", len(sink.entries))
	}
	row := sink.entries[0]
	if got := row["status_code"]; got != float64(499) {
		t.Errorf("logged status = %v, want 499", got)
	}
	if got := row["error_code"]; got != "client_cancelled" {
		t.Errorf("logged error code = %v, want client_cancelled", got)
	}
	if got := row["error_source"]; got != "client" {
		t.Errorf("logged error source = %v, want client", got)
	}
}
