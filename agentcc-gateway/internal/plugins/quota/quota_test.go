package quota

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/redis/go-redis/v9"
)

type fakeRedisHook map[string]string

func (h fakeRedisHook) DialHook(next redis.DialHook) redis.DialHook { return next }

func (h fakeRedisHook) ProcessHook(redis.ProcessHook) redis.ProcessHook {
	return func(_ context.Context, cmd redis.Cmder) error {
		h.answer(cmd)
		return cmd.Err()
	}
}

func (h fakeRedisHook) ProcessPipelineHook(redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return func(_ context.Context, cmds []redis.Cmder) error {
		for _, cmd := range cmds {
			h.answer(cmd)
		}
		return nil
	}
}

func (h fakeRedisHook) answer(cmd redis.Cmder) {
	sc, ok := cmd.(*redis.StringCmd)
	if !ok || cmd.Name() != "get" || len(cmd.Args()) != 2 {
		cmd.SetErr(errors.New("fakeRedisHook answers GET only"))
		return
	}
	if val, exists := h[fmt.Sprint(cmd.Args()[1])]; exists {
		sc.SetVal(val)
		return
	}
	sc.SetErr(redis.Nil)
}

func newFakeRedis(t *testing.T, values fakeRedisHook) *redis.Client {
	t.Helper()
	c := redis.NewClient(&redis.Options{Addr: "127.0.0.1:1", MaxRetries: -1})
	c.AddHook(values)
	t.Cleanup(func() { _ = c.Close() })
	return c
}

func TestQuotaPlugin_TotalSpendPauseBlocksGatewayRequests(t *testing.T) {
	const orgID = "org-v2-capped"
	store := fakeRedisHook{
		"quota:" + orgID + ":gateway_requests": "-1", // unlimited paid plan
		"pause:" + orgID + ":total_spend":      "1",
	}
	p := New(newFakeRedis(t, store), true)
	rc := &models.RequestContext{
		Metadata: map[string]string{tenant.MetadataKeyOrgID: orgID},
	}

	res := p.ProcessRequest(context.Background(), rc)
	if res.Error == nil {
		t.Fatalf("expected request to be rejected when pause:%s:total_spend is set", orgID)
	}
	if res.Error.Status != http.StatusTooManyRequests {
		t.Fatalf("status = %d, want 429", res.Error.Status)
	}
	if res.Error.Code != "usage_paused" {
		t.Fatalf("code = %q, want usage_paused", res.Error.Code)
	}
	if !strings.Contains(strings.ToLower(res.Error.Message), "total spend cap") {
		t.Fatalf("message = %q, want mention of total spend cap", res.Error.Message)
	}

	// Clearing pause:{org}:total_spend allows the request.
	delete(store, "pause:"+orgID+":total_spend")
	res2 := p.ProcessRequest(context.Background(), rc)
	if res2.Error != nil {
		t.Fatalf("expected request allowed after clearing total_spend pause, got %+v", res2.Error)
	}
}

func TestQuotaPlugin_GatewayRequestsPauseStillBlocks(t *testing.T) {
	const orgID = "org-gw-paused"
	store := fakeRedisHook{
		"quota:" + orgID + ":gateway_requests": "-1",
		"pause:" + orgID + ":gateway_requests": "1",
	}
	p := New(newFakeRedis(t, store), true)
	rc := &models.RequestContext{
		Metadata: map[string]string{tenant.MetadataKeyOrgID: orgID},
	}
	res := p.ProcessRequest(context.Background(), rc)
	if res.Error == nil || res.Error.Status != http.StatusTooManyRequests || res.Error.Code != "usage_paused" {
		t.Fatalf("expected 429 usage_paused, got %+v", res.Error)
	}
}

func TestQuotaPlugin_FloatQuotaValues(t *testing.T) {
	cases := []struct {
		name      string
		quotaVal  string
		usageVal  string
		wantError bool
	}{
		{name: "strict zero float blocks zero usage", quotaVal: "0.0", usageVal: "0", wantError: true},
		{name: "unlimited negative float allows", quotaVal: "-1.0", usageVal: "500000", wantError: false},
		{name: "positive float allows below limit", quotaVal: "250000.0", usageVal: "150000", wantError: false},
		{name: "positive float blocks at limit", quotaVal: "250000.0", usageVal: "250000", wantError: true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			const orgID = "org-float-quota"
			store := fakeRedisHook{
				"quota:" + orgID + ":gateway_requests":          tc.quotaVal,
				"usage:" + orgID + ":gateway_requests:lifetime": tc.usageVal,
			}
			p := New(newFakeRedis(t, store), true)
			rc := &models.RequestContext{
				Metadata: map[string]string{tenant.MetadataKeyOrgID: orgID},
			}
			res := p.ProcessRequest(context.Background(), rc)
			if tc.wantError {
				if res.Error == nil || res.Error.Status != http.StatusTooManyRequests || res.Error.Code != "quota_exceeded" {
					t.Fatalf("got %+v, want 429 quota_exceeded", res.Error)
				}
			} else if res.Error != nil {
				t.Fatalf("got unexpected error %+v", res.Error)
			}
		})
	}
}

func TestQuotaPlugin_DeveloperLifetimeCapDoesNotResetOnMonthRollover(t *testing.T) {
	const orgID = "org-dev-lifetime"
	period := time.Now().UTC().Format("2006-01")
	// Even when the current monthly bucket is 0 (simulating the 1st of a new month),
	// an exhausted lifetime sign-up quota must still reject with 429 quota_exceeded.
	store := fakeRedisHook{
		"quota:" + orgID + ":gateway_requests":           "100000",
		"usage:" + orgID + ":gateway_requests:lifetime":  "100000",
		"usage:" + orgID + ":gateway_requests:" + period: "0",
	}
	p := New(newFakeRedis(t, store), true)
	rc := &models.RequestContext{
		Metadata: map[string]string{tenant.MetadataKeyOrgID: orgID},
	}
	res := p.ProcessRequest(context.Background(), rc)
	if res.Error == nil || res.Error.Status != http.StatusTooManyRequests || res.Error.Code != "quota_exceeded" {
		t.Fatalf("expected 429 quota_exceeded across month rollover, got %+v", res.Error)
	}
}

func TestQuotaPlugin_DeveloperLifetimeUnderLimitAllows(t *testing.T) {
	const orgID = "org-dev-under"
	store := fakeRedisHook{
		"quota:" + orgID + ":gateway_requests":          "100000",
		"usage:" + orgID + ":gateway_requests:lifetime": "99999",
	}
	p := New(newFakeRedis(t, store), true)
	rc := &models.RequestContext{
		Metadata: map[string]string{tenant.MetadataKeyOrgID: orgID},
	}
	if res := p.ProcessRequest(context.Background(), rc); res.Error != nil {
		t.Fatalf("expected request under lifetime cap to pass, got %+v", res.Error)
	}
}

func TestQuotaPlugin_MonthlyFallbackEnforcesExistingOrgBeforeLifetimeBackfill(t *testing.T) {
	const orgID = "org-dev-upgrade-carryover"
	period := time.Now().UTC().Format("2006-01")
	// Existing Developer org before lifetime counter backfill: only monthly key exists.
	store := fakeRedisHook{
		"quota:" + orgID + ":gateway_requests":           "100000",
		"usage:" + orgID + ":gateway_requests:" + period: "100000",
	}
	p := New(newFakeRedis(t, store), true)
	rc := &models.RequestContext{
		Metadata: map[string]string{tenant.MetadataKeyOrgID: orgID},
	}
	res := p.ProcessRequest(context.Background(), rc)
	if res.Error == nil || res.Error.Status != http.StatusTooManyRequests || res.Error.Code != "quota_exceeded" {
		t.Fatalf("expected 429 quota_exceeded from monthly carryover counter, got %+v", res.Error)
	}
}
