package quota

import (
	"context"
	"errors"
	"net"
	"net/http"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/redis/go-redis/v9"
)

// A Redis that cannot answer refuses the request with 503
// budget_state_unavailable and tells the client when to retry.
func TestQuotaPlugin_StateUnavailableSetsRetryAfter(t *testing.T) {
	c := redis.NewClient(&redis.Options{Addr: "127.0.0.1:1", MaxRetries: -1, DialTimeout: 200 * time.Millisecond})
	t.Cleanup(func() { _ = c.Close() })

	res := New(c, true).ProcessRequest(context.Background(), &models.RequestContext{
		Metadata: map[string]string{tenant.MetadataKeyOrgID: "org-redis-down"},
	})
	if res.Error == nil || res.Error.Status != http.StatusServiceUnavailable || res.Error.Code != "budget_state_unavailable" {
		t.Fatalf("expected 503 budget_state_unavailable, got %+v", res.Error)
	}
	if res.Error.RetryAfter != "1" {
		t.Fatalf("Retry-After = %q, want 1", res.Error.RetryAfter)
	}
}

func TestARequestWithoutATurnForItsCheckIsRefused(t *testing.T) {
	asked := false
	plugin := New(redis.NewClient(&redis.Options{Dialer: func(context.Context, string, string) (net.Conn, error) {
		asked = true
		return nil, errors.New("not reachable")
	}}), true)
	plugin.WaitForTurn(func(context.Context) (func(), error) { return nil, errors.New("none is free") })
	got := plugin.ProcessRequest(t.Context(), &models.RequestContext{Metadata: map[string]string{tenant.MetadataKeyOrgID: "org-1"}}).Error
	if got == nil || got.Status != http.StatusServiceUnavailable || got.Code != "budget_state_unavailable" {
		t.Errorf("without a turn: %v, want 503 budget_state_unavailable", got)
	}
	if asked {
		t.Error("Redis was asked without a turn")
	}
}
