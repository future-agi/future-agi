package mcp

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// TestClientOperatorLogsRedactSecretsAndOmitHTTPBodies verifies that every
// operator log site in mcp.Client applies full RedactSecrets (stripping
// key-shaped tokens and bearer tokens that RedactForCaller leaves alone) and
// logs error class and status instead of whole upstream HTTP error bodies.
func TestClientOperatorLogsRedactSecretsAndOmitHTTPBodies(t *testing.T) {
	const (
		httpBodyMarker = "mcp-upstream-body-marker-8821"
		shapedSecret   = "sk-proj-AbCdEf1234567890AbCdEf1234567890"
		bearerSecret   = "mcp-upstream-bearer-secret-9941"
	)
	configSecret := "mcp-config-secret-" + strings.Repeat("a", 16)
	models.AddConfigSecrets(configSecret)

	var initCount atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var msg Message
		if err := json.NewDecoder(r.Body).Decode(&msg); err != nil {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		switch msg.Method {
		case MethodInitialize:
			// First handshake succeeds so discovery, ping, and reconnect run;
			// reconnect's initialize fails with HTTP 503 + body marker + secret.
			if initCount.Add(1) == 1 {
				w.Header().Set("Content-Type", "application/json")
				_ = json.NewEncoder(w).Encode(Message{
					JSONRPC: "2.0",
					ID:      msg.ID,
					Result:  json.RawMessage(`{"protocolVersion":"2025-03-26","capabilities":{},"serverInfo":{"name":"mock","version":"1.0"}}`),
				})
				return
			}
			w.WriteHeader(http.StatusServiceUnavailable)
			fmt.Fprintf(w, "reconnect boom %s key=%s Authorization: Bearer %s", httpBodyMarker, shapedSecret, bearerSecret)
		case MethodInitialized:
			w.WriteHeader(http.StatusInternalServerError)
			fmt.Fprintf(w, "initialized boom %s key=%s Authorization: Bearer %s", httpBodyMarker, shapedSecret, bearerSecret)
		case MethodToolsList:
			w.WriteHeader(http.StatusBadGateway)
			fmt.Fprintf(w, "tools boom %s key=%s", httpBodyMarker, shapedSecret)
		case MethodResourcesList:
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(Message{
				JSONRPC: "2.0",
				ID:      msg.ID,
				Error: &RPCError{
					Code:    -32603,
					Message: fmt.Sprintf("resources rpc denied key=%s Authorization: Bearer %s", shapedSecret, bearerSecret),
				},
			})
		case MethodPromptsList:
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(Message{
				JSONRPC: "2.0",
				ID:      msg.ID,
				Error: &RPCError{
					Code:    -32602,
					Message: fmt.Sprintf("prompts rpc denied secret=%s key=%s", configSecret, shapedSecret),
				},
			})
		case MethodPing:
			w.Header().Set("Content-Type", "application/json")
			fmt.Fprintf(w, "ping boom %s key=%s", httpBodyMarker, shapedSecret)
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	t.Cleanup(upstream.Close)

	logs := &lockedBuffer{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
	t.Cleanup(func() { slog.SetDefault(prev) })

	client := NewClient(ClientConfig{
		ServerID:      "mock-upstream",
		URL:           upstream.URL,
		TransportType: "http",
		PingInterval:  15 * time.Millisecond,
	})
	t.Cleanup(func() { _ = client.Close() })

	client.reconnectBase = 15 * time.Millisecond
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if err := client.Connect(ctx); err != nil {
		t.Fatalf("Connect: %v", err)
	}

	// Wait for 3 failed pings to trigger reconnect and log "mcp reconnect failed".
	deadline := time.Now().Add(5 * time.Second)
	for !strings.Contains(logs.String(), "mcp reconnect failed") {
		if time.Now().After(deadline) {
			t.Fatalf("timed out waiting for mcp reconnect failed log; captured:\n%s", logs.String())
		}
		time.Sleep(15 * time.Millisecond)
	}
	_ = client.Close()

	out := logs.String()

	// All 6 operator log sites must have fired with structured class/status fields.
	for _, want := range []string{
		"failed to send initialized notification",
		"tool discovery failed",
		"resource discovery failed (may not be supported)",
		"prompt discovery failed (may not be supported)",
		"mcp ping failed",
		"mcp reconnect failed",
		"error_class=http_status",
		"status=500",
		"status=502",
		"status=503",
		"error_class=rpc_error",
		"rpc_code=-32603",
		"rpc_code=-32602",
		"error=\"tools/list: http 502\"",
		"error=\"initialize: http 503\"",
		"error=\"resources/list: JSON-RPC error -32603\"",
	} {
		if !strings.Contains(out, want) {
			t.Errorf("operator logs missing %q:\n%s", want, out)
		}
	}

	// Whole HTTP error bodies and all secret forms must never appear in operator logs.
	for label, forbidden := range map[string]string{
		"HTTP error body marker": httpBodyMarker,
		"key-shaped secret":      shapedSecret,
		"bearer token":           bearerSecret,
		"configured secret":      configSecret,
	} {
		if strings.Contains(out, forbidden) {
			t.Errorf("operator logs leaked %s", label)
		}
	}
}
