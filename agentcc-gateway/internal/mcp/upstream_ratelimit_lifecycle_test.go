package mcp

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp/upstream/wire"
)

func TestUpstreamRateLimitHealthProbe(t *testing.T) {
	for _, status := range []int{429, 503} {
		t.Run(fmt.Sprint(status), func(t *testing.T) {
			var calls atomic.Int32
			up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls.Add(1)
				w.Header().Set("Retry-After", "17")
				w.WriteHeader(status)
			}))
			defer up.Close()
			tr := NewHTTPTransport(up.URL, AuthConfig{})
			defer tr.Close()
			client := NewClient(ClientConfig{ServerID: "limited"})
			defer client.Close()
			for i := 0; i < 3; i++ {
				if err := client.ping(context.Background(), tr); err != nil {
					t.Errorf("probe %d: live throttled upstream treated as unavailable: %v", i, err)
				}
			}
			if calls.Load() != 3 {
				t.Errorf("got %d requests, want three probes without retries", calls.Load())
			}
		})
	}
}

func TestUpstreamRateLimitListenerDoesNotRetry(t *testing.T) {
	for _, era := range []string{ProtocolVersion, wire.Version2026} {
		t.Run(era, func(t *testing.T) {
			var calls atomic.Int32
			up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls.Add(1)
				w.Header().Set("Retry-After", "3600")
				w.WriteHeader(http.StatusTooManyRequests)
			}))
			defer up.Close()
			tr := NewHTTPTransport(up.URL, AuthConfig{})
			defer tr.Close()
			sid := "session"
			tr.sessionID.Store(&sid)
			client := NewClient(ClientConfig{ServerID: "limited"})
			defer client.Close()
			client.useEra(tr, era)
			ctx, cancel := context.WithTimeout(context.Background(), 1500*time.Millisecond)
			defer cancel()
			client.listenLoop(ctx, tr)
			if ctx.Err() != nil {
				t.Error("throttled listener did not stop without automatic retries")
			}
			if calls.Load() != 1 {
				t.Errorf("got %d stream requests, want one", calls.Load())
			}
			select {
			case <-client.refresh:
				t.Error("throttled listener scheduled an automatic list refresh")
			default:
			}
		})
	}
}

func TestUpstreamRateLimitRecoveryPreservesHint(t *testing.T) {
	for _, era := range []string{ProtocolVersion, wire.Version2026} {
		t.Run(era, func(t *testing.T) {
			var calls atomic.Int32
			up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				calls.Add(1)
				var msg Message
				if err := json.NewDecoder(r.Body).Decode(&msg); err != nil {
					t.Error(err)
					return
				}
				switch msg.Method {
				case MethodToolsCall:
					if era == wire.Version2026 {
						w.Header().Set("Content-Type", "application/json")
						w.WriteHeader(http.StatusBadRequest)
						fmt.Fprintf(w, `{"jsonrpc":"2.0","id":%s,"error":{"code":%d,"message":"unsupported"}}`, msg.ID, wire.CodeUnsupportedVersion)
					} else {
						w.WriteHeader(http.StatusNotFound)
					}
				case MethodServerDiscover:
					w.WriteHeader(http.StatusNotFound)
				case MethodInitialize:
					w.Header().Set("Retry-After", "17")
					w.WriteHeader(http.StatusTooManyRequests)
				default:
					t.Errorf("unexpected method %q", msg.Method)
				}
			}))
			defer up.Close()
			tr := NewHTTPTransport(up.URL, AuthConfig{})
			defer tr.Close()
			sid := "expired-session"
			tr.sessionID.Store(&sid)
			client := NewClient(ClientConfig{ServerID: "limited"})
			defer client.Close()
			client.useEra(tr, era)
			ctx, cancel := context.WithTimeout(context.Background(), time.Second)
			defer cancel()
			_, err := client.exchange(ctx, tr, MethodToolsCall, json.RawMessage(`{"name":"test","arguments":{}}`), sendOptions{}, mirrorInput{})
			if err == nil {
				t.Fatal("expected recovery failure")
			}
			denial := upstreamFailure(&CallContext{}, "tool call failed", err)
			if denial.Code != "upstream_rate_limited" || denial.RetryAfterSec != 17 {
				t.Errorf("recovery lost throttle: %+v (error: %v)", denial, err)
			}
			wantCalls := int32(2)
			if era == wire.Version2026 {
				wantCalls = 3
			}
			if calls.Load() != wantCalls {
				t.Errorf("got %d requests, want %d without retrying the throttle", calls.Load(), wantCalls)
			}
		})
	}
}
