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
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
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
	period := time.Now().UTC().Format("2006-01")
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
				"quota:" + orgID + ":gateway_requests":           tc.quotaVal,
				"usage:" + orgID + ":gateway_requests:" + period: tc.usageVal,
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

// A missing key and a broken connection in one read: the first answer says
// "nothing there", so the second must not be lost behind it.
func TestQuotaPlugin_ConnectionLostBeforeThePauseIsRead(t *testing.T) {
	for _, lost := range []string{"pause:org-1:gateway_requests", "pause:org-1:total_spend", "pause:org-1:payment"} {
		client := redis.NewClient(&redis.Options{Addr: "127.0.0.1:1", MaxRetries: -1})
		client.AddHook(brokenAt(lost))
		t.Cleanup(func() { _ = client.Close() })
		result := New(client, true).ProcessRequest(context.Background(), &models.RequestContext{
			Metadata: map[string]string{tenant.MetadataKeyOrgID: "org-1"},
		})
		if result.Error == nil || result.Error.Code != "budget_state_unavailable" {
			t.Errorf("%s was not read: %+v, want budget_state_unavailable", lost, result.Error)
		}
	}
}

// brokenAt answers "nothing there" for every key but one, whose read fails.
type brokenAt string

func (brokenAt) DialHook(next redis.DialHook) redis.DialHook          { return next }
func (brokenAt) ProcessHook(next redis.ProcessHook) redis.ProcessHook { return next }
func (b brokenAt) ProcessPipelineHook(redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return func(_ context.Context, cmds []redis.Cmder) error {
		for _, cmd := range cmds {
			cmd.SetErr(redis.Nil)
			if cmd.Args()[1] == string(b) {
				cmd.SetErr(errors.New("connection reset"))
			}
		}
		return redis.Nil
	}
}

func TestQuotaPlugin_NoPublishedLimitIsNoLimit(t *testing.T) {
	for name, store := range map[string]fakeRedisHook{
		"expired while idle": {"usage:org-idle:gateway_requests:lifetime": "100001"},
		"unreadable":         {"usage:org-idle:gateway_requests:lifetime": "100001", "quota:org-idle:gateway_requests": "n/a"},
	} {
		t.Run(name, func(t *testing.T) {
			p := New(newFakeRedis(t, store), true)
			rc := &models.RequestContext{Metadata: map[string]string{tenant.MetadataKeyOrgID: "org-idle"}}
			if res := p.ProcessRequest(context.Background(), rc); res.Error != nil {
				t.Fatalf("got %+v, want the request to pass", res.Error)
			}
		})
	}
}

// fakeQuotaRedis answers the plugin's pipelined GETs from a map.
type fakeQuotaRedis struct {
	redis.Scripter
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

func TestQuotaCountsThisMonthOnly(t *testing.T) {
	usageKey := "usage:org-1:gateway_requests:" + time.Now().UTC().Format("2006-01")
	rdb := &fakeQuotaRedis{kv: map[string]string{
		"quota:org-1:gateway_requests":          "0.0",
		"usage:org-1:gateway_requests:lifetime": "5",
	}}
	p := New(rdb, true)
	rc := &models.RequestContext{Metadata: map[string]string{tenant.MetadataKeyOrgID: "org-1"}}
	res := p.ProcessRequest(context.Background(), rc)
	if res.Error == nil || res.Error.Status != http.StatusTooManyRequests || res.Error.Code != "quota_exceeded" {
		t.Fatalf("expected 429 quota_exceeded for a published zero allowance, got %+v", res)
	}

	// A free org far past 100,000 requests over its life keeps its monthly allowance.
	rdb.kv["quota:org-1:gateway_requests"] = "100000.0"
	rdb.kv["usage:org-1:gateway_requests:lifetime"] = "5000000"
	rdb.kv[usageKey] = "99999"
	if res := p.ProcessRequest(context.Background(), rc); res.Error != nil {
		t.Fatalf("expected request 100000 of the month allowed, got %+v", res.Error)
	}
	rdb.kv[usageKey] = "100000"
	res2 := p.ProcessRequest(context.Background(), rc)
	if res2.Error == nil || res2.Error.Code != "quota_exceeded" {
		t.Fatalf("expected the monthly allowance to block at 100000, got %+v", res2)
	}

	rdb.kv[usageKey] = "0"
	rdb.kv["pause:org-1:total_spend"] = "1"
	res3 := p.ProcessRequest(context.Background(), rc)
	if res3.Error == nil || res3.Error.Code != "usage_paused" {
		t.Fatalf("expected usage_paused when pause:{org}:total_spend=1, got %+v", res3)
	}
}

// The published limit expires an hour after an org's last usage event. A paid
// org ("-1") must not fall back to the free limit then.
func TestQuotaMissingOrUnreadableLimitAdmits(t *testing.T) {
	period := time.Now().UTC().Format("2006-01")
	for name, quota := range map[string]string{"missing": "", "unreadable": "not-a-number"} {
		t.Run(name, func(t *testing.T) {
			kv := map[string]string{
				"usage:org-paid:gateway_requests:lifetime":  "5000000",
				"usage:org-paid:gateway_requests:" + period: "250000",
			}
			if quota != "" {
				kv["quota:org-paid:gateway_requests"] = quota
			}
			p := New(&fakeQuotaRedis{kv: kv}, true)
			rc := &models.RequestContext{Metadata: map[string]string{tenant.MetadataKeyOrgID: "org-paid"}}
			if res := p.ProcessRequest(context.Background(), rc); res.Error != nil {
				t.Fatalf("expected request admitted without a known limit, got %+v", res.Error)
			}

			// A pause still refuses, whatever the limit.
			kv["pause:org-paid:total_spend"] = "1"
			res := p.ProcessRequest(context.Background(), rc)
			if res.Error == nil || res.Error.Code != "usage_paused" {
				t.Fatalf("expected usage_paused, got %+v", res)
			}
		})
	}
}

func TestSpendPaused(t *testing.T) {
	for name, tc := range map[string]struct {
		key  string
		want bool
	}{
		"credit budget":       {"pause:org-1:managed_spend", true},
		"monthly spend limit": {"pause:org-1:total_spend", true},
		"another budget":      {"pause:org-1:gateway_requests", false},
		"another org":         {"pause:org-2:managed_spend", false},
	} {
		t.Run(name, func(t *testing.T) {
			p := New(newFakeRedis(t, fakeRedisHook{tc.key: "2026-12"}), true)
			p.now = func() time.Time { return time.Date(2026, 12, 30, 0, 0, 0, 0, time.UTC) }
			got, err := p.SpendPaused(context.Background(), "org-1")
			if got != tc.want || err != nil {
				t.Fatalf("SpendPaused = %v, %v, want %v", got, err, tc.want)
			}
		})
	}
}

func TestTotalSpendPauses(t *testing.T) {
	pauses := TotalSpendPauses(context.Background(), newFakeRedis(t, fakeRedisHook{
		"pause:org-1:total_spend":      "2026-12",
		"pause:org-2:managed_spend":    "2026-12",
		"pause:org-3:gateway_requests": "2026-12",
		"pause:org-4:total_spend":      "1",
	}), []string{"org-1", "org-2", "org-3", "org-4", "org-5"})
	for i, want := range []string{"2026-12", "", "", "1", ""} {
		if pauses[i].Month != want || pauses[i].Err != nil {
			t.Errorf("org-%d: %+v, want %q", i+1, pauses[i], want)
		}
	}

	one := redis.NewClient(&redis.Options{Addr: "127.0.0.1:1", MaxRetries: -1})
	one.AddHook(brokenAt("pause:org-2:total_spend"))
	none := redis.NewClient(&redis.Options{Addr: "127.0.0.1:1", MaxRetries: -1})
	t.Cleanup(func() { _, _ = one.Close(), none.Close() })
	for name, tc := range map[string]struct {
		client *redis.Client
		failed []bool
	}{
		"one was not read": {one, []bool{false, true, false}},
		"no server":        {none, []bool{true, true, true}},
	} {
		for i, pause := range TotalSpendPauses(context.Background(), tc.client, []string{"org-1", "org-2", "org-3"}) {
			if pause.Month != "" || (pause.Err != nil) != tc.failed[i] {
				t.Errorf("%s: org-%d: %+v, want an error: %t", name, i+1, pause, tc.failed[i])
			}
		}
	}
}

// "Not paused" is only said after both pauses were read.
func TestSpendPausedFailsWhenAPauseWasNotRead(t *testing.T) {
	for _, lost := range []string{"pause:org-1:managed_spend", "pause:org-1:total_spend", "pause:org-1:payment"} {
		client := redis.NewClient(&redis.Options{Addr: "127.0.0.1:1", MaxRetries: -1})
		client.AddHook(brokenAt(lost))
		t.Cleanup(func() { _ = client.Close() })
		if paused, err := New(client, true).SpendPaused(context.Background(), "org-1"); err == nil {
			t.Errorf("%s was not read: SpendPaused = %v without an error", lost, paused)
		}
	}
	for retries := range 3 {
		client := redis.NewClient(&redis.Options{Addr: "127.0.0.1:1", MaxRetries: retries, MinRetryBackoff: time.Microsecond, MaxRetryBackoff: time.Microsecond})
		t.Cleanup(func() { _ = client.Close() })
		if paused, err := New(client, true).SpendPaused(context.Background(), "org-1"); err == nil {
			t.Errorf("no server, %d retries: SpendPaused = %v without an error", retries, paused)
		}
	}
}

type resilientQuotaRunner struct {
	rdb         redis.UniversalClient
	runErr      error
	callbackErr error
	calls       int
}

func (r *resilientQuotaRunner) Run(fn func(redis.UniversalClient) error) error {
	r.calls++
	if r.runErr != nil {
		return r.runErr
	}
	r.callbackErr = fn(r.rdb)
	return r.callbackErr
}

func (r *resilientQuotaRunner) Redis() redis.UniversalClient { return r.rdb }

func TestQuotaPluginResilientOpenCircuitReturns503(t *testing.T) {
	runner := &resilientQuotaRunner{
		rdb:    newFakeRedis(t, nil),
		runErr: redisstate.ErrCircuitOpen,
	}
	plugin := NewResilient(runner, true)
	result := plugin.ProcessRequest(context.Background(), &models.RequestContext{
		Metadata: map[string]string{tenant.MetadataKeyOrgID: "org-open"},
	})
	if result.Error == nil || result.Error.Status != http.StatusServiceUnavailable || result.Error.Code != "budget_state_unavailable" {
		t.Fatalf("open circuit result = %+v, want 503 budget_state_unavailable", result.Error)
	}
	if runner.calls != 1 {
		t.Fatalf("runner calls = %d, want 1", runner.calls)
	}
}

func TestQuotaPluginResilientTurnWaitDoesNotEnterBreaker(t *testing.T) {
	runner := &resilientQuotaRunner{rdb: newFakeRedis(t, nil)}
	plugin := NewResilient(runner, true)
	plugin.WaitForTurn(func(context.Context) (func(), error) {
		return nil, errors.New("no local turn")
	})
	result := plugin.ProcessRequest(context.Background(), &models.RequestContext{
		Metadata: map[string]string{tenant.MetadataKeyOrgID: "org-turn"},
	})
	if result.Error == nil || result.Error.Status != http.StatusServiceUnavailable || result.Error.Code != "budget_state_unavailable" {
		t.Fatalf("turn wait result = %+v, want 503 budget_state_unavailable", result.Error)
	}
	if runner.calls != 0 {
		t.Fatalf("runner calls = %d, want 0 after a local turn refusal", runner.calls)
	}
}

func TestQuotaPluginResilientCallerContextDoesNotTripBreaker(t *testing.T) {
	for _, tc := range []struct {
		name string
		ctx  func() (context.Context, context.CancelFunc)
	}{
		{name: "cancel", ctx: func() (context.Context, context.CancelFunc) {
			ctx, cancel := context.WithCancel(context.Background())
			cancel()
			return ctx, func() {}
		}},
		{name: "deadline", ctx: func() (context.Context, context.CancelFunc) {
			return context.WithDeadline(context.Background(), time.Now().Add(-time.Second))
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx, cancel := tc.ctx()
			defer cancel()
			runner := &resilientQuotaRunner{rdb: newFakeRedis(t, nil)}
			plugin := NewResilient(runner, true)
			result := plugin.ProcessRequest(ctx, &models.RequestContext{
				Metadata: map[string]string{tenant.MetadataKeyOrgID: "org-caller"},
			})
			if result.Error == nil || result.Error.Code != models.ErrEndedBeforeCall(ctx).Code {
				t.Fatalf("caller context result = %+v, want %s", result.Error, models.ErrEndedBeforeCall(ctx).Code)
			}
			if runner.calls != 1 {
				t.Fatalf("runner calls = %d, want 1", runner.calls)
			}
			if runner.callbackErr != nil {
				t.Fatalf("callback error = %v, want nil so caller cancellation does not trip breaker", runner.callbackErr)
			}
		})
	}
}

func TestQuotaPlugin_PaymentPauseAndMonthRollover(t *testing.T) {
	dec := func() time.Time { return time.Date(2026, 12, 15, 0, 0, 0, 0, time.UTC) }
	jan := func() time.Time { return time.Date(2027, 1, 2, 0, 0, 0, 0, time.UTC) }
	orgID := "org-rollover"

	t.Run("payment pause returns 402 and does not auto-clear on month roll", func(t *testing.T) {
		rdb := newFakeRedis(t, fakeRedisHook{
			"pause:" + orgID + ":payment": "2026-11",
		})
		p := New(rdb, true)
		p.now = jan
		rc := &models.RequestContext{Metadata: map[string]string{tenant.MetadataKeyOrgID: orgID}}

		res := p.ProcessRequest(context.Background(), rc)
		if res.Error == nil {
			t.Fatal("expected payment pause to block request")
		}
		if res.Error.Status != http.StatusPaymentRequired || res.Error.Code != "payment_paused" {
			t.Fatalf("got status=%d code=%q, want 402 payment_paused", res.Error.Status, res.Error.Code)
		}
		if res.Error.Message != PaymentPausedMessage {
			t.Fatalf("got message=%q, want %q", res.Error.Message, PaymentPausedMessage)
		}

		paused, err := p.SpendPaused(context.Background(), orgID)
		if err != nil || !paused {
			t.Fatalf("SpendPaused = %v, %v, want true, nil", paused, err)
		}
	})

	t.Run("stale prior-month total_spend and gateway_requests pauses do not block new month", func(t *testing.T) {
		rdb := newFakeRedis(t, fakeRedisHook{
			"pause:" + orgID + ":total_spend":      "2026-12",
			"pause:" + orgID + ":gateway_requests": "2026-12",
			"pause:" + orgID + ":managed_spend":    "2026-12",
		})
		p := New(rdb, true)
		p.now = jan
		rc := &models.RequestContext{Metadata: map[string]string{tenant.MetadataKeyOrgID: orgID}}

		if res := p.ProcessRequest(context.Background(), rc); res.Error != nil {
			t.Fatalf("expected stale December pauses to allow January request, got %+v", res.Error)
		}
		paused, err := p.SpendPaused(context.Background(), orgID)
		if err != nil || paused {
			t.Fatalf("SpendPaused = %v, %v, want false, nil for stale December pauses in January", paused, err)
		}

		// Same keys in December must still block.
		p.now = dec
		if res := p.ProcessRequest(context.Background(), rc); res.Error == nil {
			t.Fatal("expected current-month pause to block in December")
		}
		paused, err = p.SpendPaused(context.Background(), orgID)
		if err != nil || !paused {
			t.Fatalf("SpendPaused in December = %v, %v, want true, nil", paused, err)
		}
	})

	t.Run("TotalSpendPauses reads payment pause alongside total_spend", func(t *testing.T) {
		pauses := TotalSpendPauses(context.Background(), newFakeRedis(t, fakeRedisHook{
			"pause:org-pay:payment":     "2026-11",
			"pause:org-cap:total_spend": "2026-12",
		}), []string{"org-pay", "org-cap", "org-clear"})
		if !pauses[0].Payment || pauses[0].Err != nil {
			t.Fatalf("org-pay: %+v, want Payment=true Err=nil", pauses[0])
		}
		if pauses[1].Payment || pauses[1].Month != "2026-12" || pauses[1].Err != nil {
			t.Fatalf("org-cap: %+v, want Month=2026-12 Payment=false", pauses[1])
		}
		if pauses[2].Payment || pauses[2].Month != "" || pauses[2].Err != nil {
			t.Fatalf("org-clear: %+v, want empty", pauses[2])
		}
	})
}
