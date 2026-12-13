package quota

import (
	"context"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/redis/go-redis/v9"
)

type fakeQuotaRedis struct {
	kv map[string]string
}

func (f *fakeQuotaRedis) Get(ctx context.Context, key string) *redis.StringCmd {
	cmd := redis.NewStringCmd(ctx, "get", key)
	if v, ok := f.kv[key]; ok {
		cmd.SetVal(v)
	} else {
		cmd.SetErr(redis.Nil)
	}
	return cmd
}

type fakeQuotaPipe struct {
	redis.Pipeliner
	kv   map[string]string
	cmds []*redis.StringCmd
	keys []string
}

func (p *fakeQuotaPipe) Get(ctx context.Context, key string) *redis.StringCmd {
	cmd := redis.NewStringCmd(ctx, "get", key)
	p.cmds = append(p.cmds, cmd)
	p.keys = append(p.keys, key)
	return cmd
}

func (p *fakeQuotaPipe) Exec(_ context.Context) ([]redis.Cmder, error) {
	out := make([]redis.Cmder, len(p.cmds))
	for i, cmd := range p.cmds {
		if v, ok := p.kv[p.keys[i]]; ok {
			cmd.SetVal(v)
		} else {
			cmd.SetErr(redis.Nil)
		}
		out[i] = cmd
	}
	return out, nil
}

func (f *fakeQuotaRedis) Pipeline() redis.Pipeliner {
	return &fakeQuotaPipe{kv: f.kv}
}

func TestQuotaHonorsLifetimeCounterAndZeroFloatAllowance(t *testing.T) {
	rdb := &fakeQuotaRedis{kv: map[string]string{
		"quota:org-1:gateway_requests":          "0.0",
		"usage:org-1:gateway_requests:lifetime": "5",
	}}
	p := New(rdb, true)
	rc := &models.RequestContext{Metadata: map[string]string{tenant.MetadataKeyOrgID: "org-1"}}
	res := p.ProcessRequest(context.Background(), rc)
	if res.Error == nil || res.Error.Status != http.StatusTooManyRequests || res.Error.Code != "quota_exceeded" {
		t.Fatalf("expected 429 quota_exceeded for zero-allowance lifetime counter, got %+v", res)
	}

	rdb.kv["quota:org-1:gateway_requests"] = "10"
	rdb.kv["usage:org-1:gateway_requests:lifetime"] = "10"
	res2 := p.ProcessRequest(context.Background(), rc)
	if res2.Error == nil || res2.Error.Code != "quota_exceeded" {
		t.Fatalf("expected lifetime counter exhaustion to block across month rollover, got %+v", res2)
	}

	rdb.kv["usage:org-1:gateway_requests:lifetime"] = "0"
	rdb.kv["pause:org-1:total_spend"] = "1"
	res3 := p.ProcessRequest(context.Background(), rc)
	if res3.Error == nil || res3.Error.Code != "usage_paused" {
		t.Fatalf("expected usage_paused when pause:{org}:total_spend=1, got %+v", res3)
	}
}
