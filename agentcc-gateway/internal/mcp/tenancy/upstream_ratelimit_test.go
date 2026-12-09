package tenancy

import (
	"errors"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/mcp/upstream/ratelimit"
)

// RL-06: building a cold personal connector whose SSE opening GET answers
// 429 Retry-After 45 reports the upstream's throttle, not auth_required /
// needs_reauth: the grant is fine, the upstream is busy. Nothing is retried.
func TestUpstreamRateLimitColdUserClientKeepsThrottle(t *testing.T) {
	var opens atomic.Int32
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		opens.Add(1)
		w.Header().Set("Retry-After", "45")
		w.WriteHeader(http.StatusTooManyRequests)
		_, _ = w.Write([]byte("vendor-private-body"))
	}))
	defer up.Close()
	r := newRig(t, Options{})
	r.push("org-a", 1, `{"enabled":true,"servers":{"github":{"url":"`+urlA+`","credential":{"mode":"per_user"}}}}`)
	_, pool := r.resolve("org-a")
	d := *r.deps.Load()
	d.ClientFactory = func(cfg mcp.ClientConfig) (mcp.UpstreamClient, error) {
		cfg.URL, cfg.TransportType = up.URL, "sse"
		return mcp.DefaultClientFactory(cfg)
	}
	r.deps.Store(&d)
	_, err := pool.Client("github", "user-one", mcp.AuthOverride{Header: http.Header{"Authorization": {"Bearer synthetic-user"}}})
	var denial *mcp.Denial
	if errors.As(err, &denial) {
		t.Fatalf("throttle became a %s denial (%v)", denial.Code, denial.Metadata)
	}
	var limited *ratelimit.Error
	if !errors.As(err, &limited) || limited.RetryAfterSec != 45 {
		t.Fatalf("throttle lost: %v", err)
	}
	if opens.Load() != 1 {
		t.Errorf("%d opening requests, want one", opens.Load())
	}
}
