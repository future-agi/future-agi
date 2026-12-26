package quota

import (
	"context"
	"errors"
	"fmt"
	"math/rand"
	"net/http"
	"os"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/redis/go-redis/v9"
)

// platform plays the billing service and the reader of the request logs on a real
// Redis: they publish the limit, count requests and free their places.
type platform struct {
	t   *testing.T
	rdb *redis.Client
	org string
}

func newPlatform(t *testing.T) *platform {
	t.Helper()
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR unset")
	}
	rdb := redis.NewClient(&redis.Options{Addr: addr, PoolSize: 50})
	pl := &platform{t: t, rdb: rdb, org: fmt.Sprintf("org-places-%d", time.Now().UnixNano())}
	t.Cleanup(func() {
		rdb.Del(context.Background(), pauseAtKey(pl.org), placesKey(pl.org), pl.usageKey())
		_ = rdb.Close()
	})
	return pl
}

func (pl *platform) usageKey() string {
	return fmt.Sprintf("usage:%s:gateway_requests:%s", pl.org, time.Now().UTC().Format("2006-01"))
}

func (pl *platform) do(cmds func(redis.Pipeliner)) {
	pl.t.Helper()
	if _, err := pl.rdb.TxPipelined(context.Background(), func(pipe redis.Pipeliner) error {
		cmds(pipe)
		return nil
	}); err != nil {
		pl.t.Fatal(err)
	}
}

func (pl *platform) publish(limit any) {
	pl.t.Helper()
	pl.do(func(p redis.Pipeliner) {
		p.Set(context.Background(), pauseAtKey(pl.org), fmt.Sprintf("%v|1", limit), time.Hour)
	})
}

func (pl *platform) count(ids ...string) {
	pl.t.Helper()
	pl.do(func(p redis.Pipeliner) {
		p.IncrByFloat(context.Background(), pl.usageKey(), float64(len(ids)))
		for _, id := range ids {
			p.ZRem(context.Background(), placesKey(pl.org), id)
		}
	})
}

func (pl *platform) places() int64 {
	pl.t.Helper()
	n, err := pl.rdb.ZCard(context.Background(), placesKey(pl.org)).Result()
	if err != nil {
		pl.t.Fatal(err)
	}
	return n
}

// placeEndsIn is how long the place of a request still stays, 0 when it has none.
func (pl *platform) placeEndsIn(id string) time.Duration {
	pl.t.Helper()
	end, err := pl.rdb.ZScore(context.Background(), placesKey(pl.org), id).Result()
	if errors.Is(err, redis.Nil) {
		return 0
	}
	if err != nil {
		pl.t.Fatal(err)
	}
	now, err := pl.rdb.Time(context.Background()).Result()
	if err != nil {
		pl.t.Fatal(err)
	}
	return time.UnixMilli(int64(end)).Sub(now)
}

func (pl *platform) gateway(longestCall time.Duration) *Plugin {
	p := New(pl.rdb, true)
	p.TakePlaces(longestCall)
	return p
}

func (pl *platform) request(id string) *models.RequestContext {
	return &models.RequestContext{RequestID: id, Metadata: map[string]string{tenant.MetadataKeyOrgID: pl.org}}
}

func (pl *platform) mustStart(p *Plugin, id string) *models.RequestContext {
	pl.t.Helper()
	rc := pl.request(id)
	if err := p.ProcessRequest(context.Background(), rc).Error; err != nil {
		pl.t.Fatalf("request %s was refused: %s", id, err.Message)
	}
	return rc
}

func wantRefused(t *testing.T, res pipeline.PluginResult, retryAfterSec int) {
	t.Helper()
	if res.Error == nil {
		t.Fatal("the request was let in past the limit")
	}
	if res.Error.Status != http.StatusTooManyRequests || res.Error.Code != "usage_paused" {
		t.Fatalf("refusal = %d %s, want 429 usage_paused", res.Error.Status, res.Error.Code)
	}
	if res.Error.RetryAfterSec != retryAfterSec {
		t.Fatalf("Retry-After = %d s, want %d", res.Error.RetryAfterSec, retryAfterSec)
	}
}

func eventually(t *testing.T, what string, ok func() bool) {
	t.Helper()
	for end := time.Now().Add(5 * time.Second); time.Now().Before(end); time.Sleep(2 * time.Millisecond) {
		if ok() {
			return
		}
	}
	t.Fatalf("not within 5 s: %s", what)
}

func TestPlaces_RequestsAtOneMomentStayWithinTheLimit(t *testing.T) {
	pl := newPlatform(t)
	pl.count("a", "b", "c", "d", "e")
	pl.publish(8)
	gateways := []*Plugin{pl.gateway(time.Minute), pl.gateway(time.Minute)}

	var letIn atomic.Int64
	var wg sync.WaitGroup
	for i := range 30 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			res := gateways[i%2].ProcessRequest(context.Background(), pl.request(fmt.Sprintf("r%d", i)))
			if res.Error == nil {
				letIn.Add(1)
			} else if res.Error.Code != "usage_paused" || res.Error.RetryAfterSec == 0 {
				t.Errorf("refusal = %+v", res.Error)
			}
		}()
	}
	wg.Wait()
	if letIn.Load() != 3 {
		t.Fatalf("%d of 30 requests were let in, want the 3 that the limit has left", letIn.Load())
	}
}

func TestPlaces_ARequestCountsOnceWhileItIsCounted(t *testing.T) {
	pl := newPlatform(t)
	pl.publish(2)
	p := pl.gateway(time.Minute)

	first := pl.mustStart(p, "first")
	p.ProcessResponse(context.Background(), first)
	pl.count("first")
	pl.mustStart(p, "second")
	wantRefused(t, p.ProcessRequest(context.Background(), pl.request("third")), placesRetryAfterSec)
	pl.count("second")

	// Nothing is running any more: only a higher limit helps now.
	wantRefused(t, p.ProcessRequest(context.Background(), pl.request("fourth")), 0)
	pl.publish(3)
	pl.mustStart(p, "fifth")
	pl.publish("none")
	pl.mustStart(p, "sixth")
	pl.mustStart(p, "seventh")
}

func TestPlaces_ARequestThatDoesNotCountGivesItsPlaceBack(t *testing.T) {
	pl := newPlatform(t)
	pl.publish(1)
	p := pl.gateway(time.Minute)
	pl.mustStart(p, "cache-hit")
	wantRefused(t, p.ProcessRequest(context.Background(), pl.request("next")), placesRetryAfterSec)

	pl.do(func(pipe redis.Pipeliner) { pipe.ZRem(context.Background(), placesKey(pl.org), "cache-hit") })

	pl.mustStart(p, "next")
}

func TestPlaces_OneRequestTakesOnePlace(t *testing.T) {
	pl := newPlatform(t)
	pl.publish(1)
	p := pl.gateway(time.Minute)
	rc := pl.mustStart(p, "two-prompts")
	// A request can go through the pipeline once for each of its prompts.
	if err := p.ProcessRequest(context.Background(), rc).Error; err != nil {
		t.Fatalf("its own place refused the request: %s", err.Message)
	}
	if pl.places() != 1 {
		t.Fatalf("%d places, want 1", pl.places())
	}
}

func TestPlaces_APlaceEndsByItself(t *testing.T) {
	within := func(got, want time.Duration) bool { return got > want-5*time.Second && got <= want }

	t.Run("after the longest call when the gateway is killed", func(t *testing.T) {
		pl := newPlatform(t)
		pl.publish(9)
		pl.mustStart(pl.gateway(10*time.Minute), "r")
		if got := pl.placeEndsIn("r"); !within(got, 10*time.Minute+countTime) {
			t.Fatalf("the place ends in %s", got)
		}
		if ttl := pl.rdb.PTTL(context.Background(), placesKey(pl.org)).Val(); !within(ttl, 10*time.Minute+countTime) {
			t.Fatalf("the key of the places ends in %s", ttl)
		}
	})

	t.Run("after the call's own time limit", func(t *testing.T) {
		pl := newPlatform(t)
		pl.publish(9)
		ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
		defer cancel()
		pl.gateway(10*time.Minute).ProcessRequest(ctx, pl.request("r"))
		if got := pl.placeEndsIn("r"); !within(got, time.Minute+countTime) {
			t.Fatalf("the place ends in %s", got)
		}
	})

	t.Run("soon after the call when its log never comes", func(t *testing.T) {
		pl := newPlatform(t)
		pl.publish(9)
		p := pl.gateway(time.Hour)
		rc := pl.mustStart(p, "r")
		p.ProcessResponse(context.Background(), rc)
		eventually(t, "the place ends after countTime", func() bool { return within(pl.placeEndsIn("r"), countTime) })
	})

	t.Run("and then another request gets it", func(t *testing.T) {
		pl := newPlatform(t)
		pl.publish(1)
		pl.do(func(pipe redis.Pipeliner) {
			pipe.ZAdd(context.Background(), placesKey(pl.org), redis.Z{Member: "lost", Score: float64(time.Now().Add(-time.Second).UnixMilli())})
		})
		pl.mustStart(pl.gateway(time.Minute), "r")
	})

	t.Run("and does not come back when it is counted first", func(t *testing.T) {
		pl := newPlatform(t)
		pl.publish(9)
		p := pl.gateway(time.Minute)
		rc := pl.mustStart(p, "r")
		pl.count("r")
		p.ProcessResponse(context.Background(), rc)
		time.Sleep(50 * time.Millisecond)
		if pl.places() != 0 {
			t.Fatal("a counted request has a place again")
		}
	})
}

func TestPlaces_AnItemThatIsSentAgainLeavesNoPlace(t *testing.T) {
	pl := newPlatform(t)
	pl.publish(1)
	p := pl.gateway(time.Hour)
	// A batch sends an item again that was refused before it reached a model, and
	// drops the log of the first try.
	ctx, dispatch := models.WithRequestScope(context.Background(), "try")
	ctx = models.WithLogRowTaker(ctx, func(models.LogRow) {})
	rc := pl.request("try")
	p.ProcessRequest(ctx, rc)
	rc.AddError(errors.New("credit is held"))
	if dispatch.Dispatched() {
		t.Fatal("nothing was sent to a model")
	}

	p.ProcessResponse(ctx, rc)

	eventually(t, "the place is free", func() bool { return pl.places() == 0 })
}

func TestPlaces_RequestsThatNeverCountTakeNone(t *testing.T) {
	pl := newPlatform(t)
	pl.publish(1)
	for name, change := range map[string]func(*models.RequestContext, *Plugin){
		"a key of the platform's own services": func(rc *models.RequestContext, _ *Plugin) { rc.Metadata["key_type"] = "internal" },
		"a key that the platform pays for": func(rc *models.RequestContext, _ *Plugin) {
			rc.Metadata[models.MetadataKeyBilling] = models.BillingPlatformFunded
		},
		"a gateway that sends no logs":           func(_ *models.RequestContext, p *Plugin) { p.TakePlaces(0) },
		"another organization that has no limit": func(rc *models.RequestContext, _ *Plugin) { rc.Metadata[tenant.MetadataKeyOrgID] = pl.org + "-other" },
	} {
		p := pl.gateway(time.Minute)
		for i := range 3 {
			rc := pl.request(fmt.Sprintf("r%d", i))
			change(rc, p)
			if err := p.ProcessRequest(context.Background(), rc).Error; err != nil {
				t.Errorf("%s: refused: %s", name, err.Message)
			}
			p.ProcessResponse(context.Background(), rc)
		}
		if pl.places() != 0 {
			t.Errorf("%s: %d places", name, pl.places())
		}
	}
}

// The platform runs an organization's prompts and evaluations with a key of its own
// in that organization, on the organization's provider keys.
func TestPlaces_WorkOfThePlatformIsNotHeldUpByTheLimit(t *testing.T) {
	pl := newPlatform(t)
	pl.publish(3)
	org := map[string]string{"org_id": pl.org}
	auth := authplugin.New(authpkg.NewKeyStore(config.AuthConfig{Enabled: true, Keys: []config.AuthKeyConfig{
		{Name: "the platform's", Key: "sk-agentcc-platform", Metadata: map[string]string{"org_id": pl.org, "auth_platform_byok": "true"}},
		{Name: "the customer's", Key: "sk-agentcc-customer", Metadata: org},
	}}), true)
	p := pl.gateway(time.Minute)
	letIn := func(key string) (n int) {
		for i := range 30 {
			rc := models.AcquireRequestContext()
			rc.RequestID, rc.Model = fmt.Sprintf("%s-%d", key, i), "gpt-4o"
			rc.Metadata["authorization"] = "Bearer " + key
			if res := auth.ProcessRequest(context.Background(), rc); res.Error != nil {
				t.Fatal(res.Error)
			}
			if p.ProcessRequest(context.Background(), rc).Error == nil {
				n++
			}
		}
		return n
	}

	if n := letIn("sk-agentcc-platform"); n != 30 || pl.places() != 0 {
		t.Errorf("%d of 30 of the platform's requests were let in, with %d places; want all, with none", n, pl.places())
	}
	if n := letIn("sk-agentcc-customer"); n != 3 {
		t.Errorf("%d of 30 of the customer's requests were let in, want the 3 of the limit", n)
	}
}

// countingHook counts what is sent to Redis, and fails scripts.
type countingHook struct {
	fakeRedisHook
	pipelines, commands *atomic.Int64
}

func (h countingHook) ProcessHook(redis.ProcessHook) redis.ProcessHook {
	return func(_ context.Context, cmd redis.Cmder) error {
		h.commands.Add(1)
		h.answer(cmd)
		return cmd.Err()
	}
}

func (h countingHook) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	inner := h.fakeRedisHook.ProcessPipelineHook(next)
	return func(ctx context.Context, cmds []redis.Cmder) error {
		h.pipelines.Add(1)
		return inner(ctx, cmds)
	}
}

func TestPlaces_OrganizationWithoutALimitCostsNoRoundTripMore(t *testing.T) {
	for name, store := range map[string]fakeRedisHook{
		"never had one": {},
		"has just removed it": {
			pauseAtKey("org-1"): "none|1766730000000000",
		},
		"has a free allowance": {
			"quota:org-1:gateway_requests":          "100",
			"usage:org-1:gateway_requests:lifetime": "7",
		},
	} {
		hook := countingHook{fakeRedisHook: store, pipelines: new(atomic.Int64), commands: new(atomic.Int64)}
		rdb := redis.NewClient(&redis.Options{Addr: "127.0.0.1:1", MaxRetries: -1})
		rdb.AddHook(hook)
		p := New(rdb, true)
		p.TakePlaces(time.Minute)
		rc := &models.RequestContext{RequestID: "r", Metadata: map[string]string{tenant.MetadataKeyOrgID: "org-1"}}

		if err := p.ProcessRequest(context.Background(), rc).Error; err != nil {
			t.Errorf("%s: refused: %s", name, err.Message)
		}
		p.ProcessResponse(context.Background(), rc)
		time.Sleep(20 * time.Millisecond)

		if hook.pipelines.Load() != 1 || hook.commands.Load() != 0 {
			t.Errorf("%s: %d pipelines and %d single commands, want one pipeline", name, hook.pipelines.Load(), hook.commands.Load())
		}
		_ = rdb.Close()
	}
}

func TestPlaces_WithoutAPlaceTheRequestIsLetInAsBefore(t *testing.T) {
	store := fakeRedisHook{pauseAtKey("org-1"): "1|1766730000000000"} // answers GET, refuses scripts
	p := New(newFakeRedis(t, store), true)
	p.TakePlaces(time.Minute)
	rc := &models.RequestContext{RequestID: "r", Metadata: map[string]string{tenant.MetadataKeyOrgID: "org-1"}}

	if err := p.ProcessRequest(context.Background(), rc).Error; err != nil {
		t.Fatalf("refused, though its organization is not paused: %s", err.Message)
	}
}

// Requests that are counted, that do not count, whose log is lost and whose gateway
// is killed, in any order, while the limit goes up and down.
func TestPlaces_RandomLives(t *testing.T) {
	seed := time.Now().UnixNano()
	rnd := rand.New(rand.NewSource(seed))
	t.Logf("seed %d", seed)
	pl := newPlatform(t)
	gateways := []*Plugin{pl.gateway(time.Minute), pl.gateway(time.Minute)}
	limit, counted, letIn := 20, 0, 0
	pl.publish(limit)
	running := map[string]*models.RequestContext{}

	for step := range 6000 {
		switch action := rnd.Intn(20); {
		case action < 10:
			id := fmt.Sprintf("r%d", step)
			rc := pl.request(id)
			res := gateways[rnd.Intn(2)].ProcessRequest(context.Background(), rc)
			free := counted+len(running) < limit
			if free != (res.Error == nil) {
				t.Fatalf("step %d: %d counted, %d running, limit %d: refusal %v", step, counted, len(running), limit, res.Error)
			}
			if res.Error == nil {
				running[id] = rc
				letIn++
			} else if again := res.Error.RetryAfterSec > 0; again != (counted < limit) {
				t.Fatalf("step %d: %d counted, limit %d: Retry-After %d", step, counted, limit, res.Error.RetryAfterSec)
			}
		case action == 10:
			limit = max(1, counted+rnd.Intn(12)-3)
			pl.publish(limit)
		default:
			for id, rc := range running { // one of them, any
				if rnd.Intn(4) > 0 { // else its gateway is killed
					gateways[rnd.Intn(2)].ProcessResponse(context.Background(), rc)
				}
				if rnd.Intn(4) > 0 {
					pl.count(id)
					counted++
				} else { // it does not count, or its place has ended
					pl.do(func(pipe redis.Pipeliner) { pipe.ZRem(context.Background(), placesKey(pl.org), id) })
				}
				delete(running, id)
				break
			}
		}
		if got := pl.places(); got != int64(len(running)) {
			t.Fatalf("step %d: %d places, %d running", step, got, len(running))
		}
	}
	t.Logf("%d let in, %d counted", letIn, counted)
	if letIn < 500 {
		t.Fatalf("only %d requests were let in: the steps prove little", letIn)
	}
}
