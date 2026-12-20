package mcp

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp/upstream/ratelimit"
	"github.com/futureagi/agentcc-gateway/internal/mcp/upstream/wire"
)

// recoveryUpstream answers a 2026 tools/call with -32022 (HTTP 400) and the
// rest of the recovery with the handler's answers, counting each method.
type recoveryUpstream struct {
	mu     sync.Mutex
	counts map[string]int
}

func (u *recoveryUpstream) count(method string) int {
	u.mu.Lock()
	defer u.mu.Unlock()
	return u.counts[method]
}

func (u *recoveryUpstream) total() int {
	u.mu.Lock()
	defer u.mu.Unlock()
	n := 0
	for _, c := range u.counts {
		n += c
	}
	return n
}

func newRecoveryUpstream(t *testing.T, answer func(w http.ResponseWriter, msg Message)) (*recoveryUpstream, *httptest.Server) {
	t.Helper()
	u := &recoveryUpstream{counts: map[string]int{}}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var msg Message
		if err := json.NewDecoder(r.Body).Decode(&msg); err != nil {
			t.Error(err)
			return
		}
		u.mu.Lock()
		u.counts[msg.Method]++
		first := u.counts[msg.Method] == 1
		u.mu.Unlock()
		if msg.Method == MethodToolsCall && first {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusBadRequest)
			fmt.Fprintf(w, `{"jsonrpc":"2.0","id":%s,"error":{"code":%d,"message":"vendor-private-unsupported"}}`, msg.ID, wire.CodeUnsupportedVersion)
			return
		}
		answer(w, msg)
	}))
	t.Cleanup(srv.Close)
	return u, srv
}

// readyClient is a 2026-era client whose current transport is tr, without
// the health, refresh and listen loops install starts.
func readyClient(t *testing.T, tr *HTTPTransport) *Client {
	t.Helper()
	client := NewClient(ClientConfig{ServerID: "limited"})
	t.Cleanup(func() { client.Close() })
	client.tmu.Lock()
	client.transport = tr
	client.tmu.Unlock()
	client.healthy.Store(true)
	client.useEra(tr, wire.Version2026)
	return client
}

func requireThrottle(t *testing.T, err error, want int) {
	t.Helper()
	var limited *ratelimit.Error
	if !errors.As(err, &limited) || limited.RetryAfterSec != want {
		t.Fatalf("throttle lost: %v (want retry_after_s %d)", err, want)
	}
	denial := upstreamFailure(&CallContext{}, "tool call failed", err)
	if denial.Code != ratelimit.Code || denial.RetryAfterSec != want {
		t.Fatalf("denial %+v, want %s with retry_after_s %d", denial, ratelimit.Code, want)
	}
	if strings.Contains(fmt.Sprint(denial.Object()), "vendor-private") {
		t.Fatalf("vendor text escaped: %+v", denial.Object())
	}
}

// RL-01: the real 2026 tools/call path (callRaw) keeps a throttle the era
// recovery met: -32022, discovery 404, legacy initialize 429 Retry-After 17.
func TestUpstreamRateLimitCallRawKeepsRecoveryThrottle(t *testing.T) {
	up, srv := newRecoveryUpstream(t, func(w http.ResponseWriter, msg Message) {
		switch msg.Method {
		case MethodServerDiscover:
			w.WriteHeader(http.StatusNotFound)
		case MethodInitialize:
			w.Header().Set("Retry-After", "17")
			w.WriteHeader(http.StatusTooManyRequests)
			fmt.Fprint(w, "vendor-private-body")
		default:
			t.Errorf("unexpected %s", msg.Method)
		}
	})
	tr := NewHTTPTransport(srv.URL, AuthConfig{})
	defer tr.Close()
	client := readyClient(t, tr)
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	_, err := client.callRaw(ctx, MethodToolsCall, map[string]json.RawMessage{"name": json.RawMessage(`"test"`), "arguments": json.RawMessage(`{}`)}, nil, CallOptions{})
	requireThrottle(t, err, 17)
	var ue *UpstreamError
	if errors.As(err, &ue) {
		t.Fatalf("callRaw reported the -32022 refusal instead of the throttle: %v", err)
	}
	if up.total() != 3 {
		t.Errorf("got %d requests, want three (call, discover, initialize) and no retry", up.total())
	}
}

// RL-02: a throttled server/discover during 2026 recovery surfaces its hint;
// it neither falls back to initialize nor replays the tool call.
func TestUpstreamRateLimitThrottledDiscoveryStopsRecovery(t *testing.T) {
	for _, tc := range []struct {
		status int
		retry  string
		want   int
	}{{http.StatusServiceUnavailable, "60", 60}, {http.StatusTooManyRequests, "9", 9}, {http.StatusTooManyRequests, "", 0}} {
		t.Run(fmt.Sprint(tc.status, "/", tc.retry), func(t *testing.T) {
			up, srv := newRecoveryUpstream(t, func(w http.ResponseWriter, msg Message) {
				switch msg.Method {
				case MethodServerDiscover:
					if tc.retry != "" {
						w.Header().Set("Retry-After", tc.retry)
					}
					w.WriteHeader(tc.status)
					fmt.Fprint(w, "vendor-private-body")
				case MethodInitialize:
					w.Header().Set("Content-Type", "application/json")
					w.Header().Set("Mcp-Session-Id", "s1")
					fmt.Fprintf(w, `{"jsonrpc":"2.0","id":%s,"result":{"protocolVersion":%q,"capabilities":{},"serverInfo":{"name":"x","version":"1"}}}`, msg.ID, ProtocolVersion)
				case MethodInitialized:
					w.WriteHeader(http.StatusAccepted)
				case MethodToolsCall:
					w.Header().Set("Content-Type", "application/json")
					fmt.Fprintf(w, `{"jsonrpc":"2.0","id":%s,"result":{"content":[]}}`, msg.ID)
				default:
					t.Errorf("unexpected %s", msg.Method)
				}
			})
			tr := NewHTTPTransport(srv.URL, AuthConfig{})
			defer tr.Close()
			client := readyClient(t, tr)
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			_, err := client.callRaw(ctx, MethodToolsCall, map[string]json.RawMessage{"name": json.RawMessage(`"test"`), "arguments": json.RawMessage(`{}`)}, nil, CallOptions{})
			requireThrottle(t, err, tc.want)
			if n := up.count(MethodInitialize); n != 0 {
				t.Errorf("throttled discovery fell back to initialize (%d)", n)
			}
			if n := up.count(MethodToolsCall); n != 1 {
				t.Errorf("tool call sent %d times, want once (no replay)", n)
			}
			if n := up.count(MethodServerDiscover); n != 1 {
				t.Errorf("discovery sent %d times, want once", n)
			}
			if !client.is2026() {
				t.Error("a throttled discovery moved the client off the 2026 era")
			}
		})
	}
}
