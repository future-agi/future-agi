package quota

import (
	"context"
	"net/http"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/redis/go-redis/v9"
)

type slowQuotaRedis struct {
	redis.Cmdable
	delay time.Duration
}

func (s *slowQuotaRedis) Get(ctx context.Context, key string) *redis.StringCmd {
	return redis.NewStringResult("", redis.Nil)
}

func (s *slowQuotaRedis) Pipeline() redis.Pipeliner {
	return &slowPipeliner{delay: s.delay}
}

type slowPipeliner struct {
	redis.Pipeliner
	delay time.Duration
}

func (p *slowPipeliner) Get(ctx context.Context, key string) *redis.StringCmd {
	return redis.NewStringResult("", redis.Nil)
}

func (p *slowPipeliner) Exec(ctx context.Context) ([]redis.Cmder, error) {
	select {
	case <-time.After(p.delay):
		return nil, redis.Nil
	case <-ctx.Done():
		return nil, ctx.Err()
	}
}

func TestQuotaPlugin_AllowsSlowNewRedisConnectionBeyond200ms(t *testing.T) {
	p := New(&slowQuotaRedis{delay: 250 * time.Millisecond}, true)
	rc := &models.RequestContext{
		Metadata: map[string]string{tenant.MetadataKeyOrgID: "org-1"},
	}

	res := p.ProcessRequest(context.Background(), rc)
	if res.Error != nil {
		t.Fatalf("expected slow 250ms Redis pipeline to succeed under %v timeout, got %+v", p.cmdTimeout(), res.Error)
	}
}

func TestQuotaPlugin_FailsClosedWhenRedisExceedsTimeout(t *testing.T) {
	p := New(&slowQuotaRedis{delay: 150 * time.Millisecond}, true)
	p.timeout = 40 * time.Millisecond
	rc := &models.RequestContext{
		Metadata: map[string]string{tenant.MetadataKeyOrgID: "org-1"},
	}

	res := p.ProcessRequest(context.Background(), rc)
	if res.Error == nil {
		t.Fatal("expected 503 budget_state_unavailable when Redis exceeds timeout")
	}
	if res.Error.Status != http.StatusServiceUnavailable || res.Error.Code != "budget_state_unavailable" {
		t.Fatalf("got status=%d code=%q, want 503 budget_state_unavailable", res.Error.Status, res.Error.Code)
	}
}
