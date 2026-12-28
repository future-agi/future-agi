package quota

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"log/slog"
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
	return pl.gatewayOn(pl.rdb, longestCall)
}

func (pl *platform) gatewayOn(rdb *redis.Client, longestCall time.Duration) *Plugin {
	ctx, kill := context.WithCancel(context.Background())
	pl.t.Cleanup(kill)
	p := New(rdb, true)
	p.TakePlaces(ctx, longestCall)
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
	whole := func(got time.Duration) bool { return got > placeLife-5*time.Second && got <= placeLife }
	// As if some of its life had passed.
	aged := func(pl *platform, id string) {
		pl.do(func(pipe redis.Pipeliner) {
			end := time.Now().Add(20 * time.Second).UnixMilli()
			pipe.ZAdd(context.Background(), placesKey(pl.org), redis.Z{Member: id, Score: float64(end)})
		})
	}

	t.Run("two minutes after its gateway was killed", func(t *testing.T) {
		pl := newPlatform(t)
		pl.publish(9)
		pl.mustStart(pl.gateway(time.Hour), "r")
		if got := pl.placeEndsIn("r"); !whole(got) {
			t.Fatalf("the place ends in %s", got)
		}
		if ttl := pl.rdb.PTTL(context.Background(), placesKey(pl.org)).Val(); !whole(ttl) {
			t.Fatalf("the key of the places ends in %s", ttl)
		}
	})

	t.Run("not while its request runs", func(t *testing.T) {
		pl := newPlatform(t)
		pl.publish(9)
		p := pl.gateway(time.Hour)
		pl.mustStart(p, "r")
		for range 3 {
			aged(pl, "r")
			p.places.renew()
			if got := pl.placeEndsIn("r"); !whole(got) {
				t.Fatalf("the place of a running request ends in %s", got)
			}
		}
	})

	t.Run("after its request when the log never comes", func(t *testing.T) {
		pl := newPlatform(t)
		pl.publish(9)
		p := pl.gateway(time.Hour)
		p.ProcessResponse(context.Background(), pl.mustStart(p, "r"))
		aged(pl, "r")
		p.places.renew() // once more, for the log to arrive
		if got := pl.placeEndsIn("r"); !whole(got) {
			t.Fatalf("the place ends in %s", got)
		}
		aged(pl, "r")
		p.places.renew()
		if got := pl.placeEndsIn("r"); got > 20*time.Second {
			t.Fatalf("the place of a finished request is renewed again: it ends in %s", got)
		}
	})

	t.Run("after the longest call when nobody said that it ended", func(t *testing.T) {
		pl := newPlatform(t)
		pl.publish(9)
		p := pl.gateway(time.Millisecond)
		pl.mustStart(p, "r")
		time.Sleep(5 * time.Millisecond)
		aged(pl, "r")
		p.places.renew()
		if got := pl.placeEndsIn("r"); got > 20*time.Second || len(p.places.renewUntil) != 0 {
			t.Fatalf("the place ends in %s, %d are kept", got, len(p.places.renewUntil))
		}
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
		pl.mustStart(p, "r")
		pl.count("r")
		p.places.renew()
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
		"a gateway that sends no logs":           func(_ *models.RequestContext, p *Plugin) { p.places = nil },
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

func TestPlaces_ARequestThatTheFreeAllowanceRefusesLeavesNoPlace(t *testing.T) {
	pl := newPlatform(t)
	pl.publish(9)
	quota := "quota:" + pl.org + ":gateway_requests"
	pl.do(func(pipe redis.Pipeliner) { pipe.Set(context.Background(), quota, "0", time.Minute) })
	p := pl.gateway(time.Minute)

	if res := p.ProcessRequest(context.Background(), pl.request("r")); res.Error == nil || res.Error.Code != "quota_exceeded" {
		t.Fatalf("refusal = %+v, want quota_exceeded", res.Error)
	}

	eventually(t, "the place is free", func() bool { return pl.places() == 0 })
}

// watched counts what is sent to a real Redis, and can put an error in place of the
// answer to a script.
type watched struct {
	roundTrips, scripts atomic.Int64
	refusal             atomic.Pointer[string]
}

type replyError string

func (e replyError) Error() string { return string(e) }
func (replyError) RedisError()     {}

func (w *watched) DialHook(next redis.DialHook) redis.DialHook { return next }

func (w *watched) ProcessHook(next redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error {
		w.roundTrips.Add(1)
		return next(ctx, cmd)
	}
}

func (w *watched) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return func(ctx context.Context, cmds []redis.Cmder) error {
		w.roundTrips.Add(1)
		err := next(ctx, cmds)
		for _, cmd := range cmds {
			if cmd.Name() != "evalsha" {
				continue
			}
			w.scripts.Add(1)
			if refusal := w.refusal.Load(); refusal != nil {
				cmd.SetErr(replyError(*refusal))
			}
		}
		return err
	}
}

func (pl *platform) watchedGateway() (*Plugin, *watched) {
	w := &watched{}
	rdb := redis.NewClient(&redis.Options{Addr: pl.rdb.Options().Addr})
	pl.t.Cleanup(func() { _ = rdb.Close() })
	p := pl.gatewayOn(rdb, time.Minute)
	rdb.AddHook(w)
	return p, w
}

func TestPlaces_ARequestCostsOneRoundTripAsBefore(t *testing.T) {
	for name, limit := range map[string]any{"no limit": nil, "a limit just removed": "none", "a limit far away": 5000000} {
		pl := newPlatform(t)
		if limit != nil {
			pl.publish(limit)
		}
		p, w := pl.watchedGateway()
		for i := range 50 {
			rc := pl.mustStart(p, fmt.Sprintf("r%d", i))
			p.ProcessResponse(context.Background(), rc)
		}
		if got := w.roundTrips.Load(); got != 50 {
			t.Errorf("%s: %d round trips for 50 requests", name, got)
		}
		p.places.renew()
		if got := w.roundTrips.Load(); got > 51 {
			t.Errorf("%s: %d round trips to renew the places of all", name, got-50)
		}
	}
}

func TestPlaces_NothingIsLoggedWhileAllIsWell(t *testing.T) {
	var logged bytes.Buffer
	before := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logged, nil)))
	t.Cleanup(func() { slog.SetDefault(before) })
	pl := newPlatform(t)
	pl.publish(1000)
	p := pl.gateway(time.Minute)
	for i := range placesPerScript + 5 {
		rc := pl.mustStart(p, fmt.Sprintf("r%d", i))
		switch i % 3 {
		case 0:
			p.ProcessResponse(context.Background(), rc)
		case 1:
			p.places.giveBack(rc)
		}
	}

	p.places.renew()
	p.places.sendFreed()
	p.places.renew()

	if logged.Len() > 0 {
		t.Fatalf("logged: %s", logged.String())
	}
}

func TestPlaces_ARedisThatKeepsNoneIsLeftAloneForAWhile(t *testing.T) {
	for _, refusal := range []string{
		"NOPERM this user has no permissions to run the 'evalsha' command",
		"READONLY You can't write against a read only replica.",
		"CROSSSLOT Keys in request don't hash to the same slot",
	} {
		pl := newPlatform(t)
		pl.publish(1000)
		p, w := pl.watchedGateway()
		w.refusal.Store(&refusal)
		for i := range 20 {
			rc := pl.mustStart(p, fmt.Sprintf("r%d", i)) // as before there were places
			if rc.Flags.PlaceTaken {
				t.Fatalf("%s: a place counts as taken", refusal)
			}
		}
		if got := w.scripts.Load(); got != 1 {
			t.Errorf("%s: asked for %d places in the same minute, want 1", refusal, got)
		}
		w.refusal.Store(nil)
		p.places.restUntil.Store(0) // the minute is over
		if rc := pl.mustStart(p, "later"); !rc.Flags.PlaceTaken {
			t.Errorf("%s: no place is taken after the minute", refusal)
		}
	}
}

func TestPlaces_ARedisThatWasStartedAnewGetsTheScriptsAgain(t *testing.T) {
	pl := newPlatform(t)
	pl.publish(1000)
	p := pl.gateway(time.Minute)
	if err := pl.rdb.ScriptFlush(context.Background()).Err(); err != nil {
		t.Fatal(err)
	}

	n := 0
	eventually(t, "requests take places again", func() bool {
		n++
		return pl.mustStart(p, fmt.Sprintf("r%d", n)).Flags.PlaceTaken
	})
}

// The refusals of a pause and of a Redis that does not answer must not depend on the
// place that is asked for in the same step.
func TestPlaces_WhatGoesWrongWithAPlaceHidesNoPause(t *testing.T) {
	pl := newPlatform(t)
	pl.publish(1000)
	pause := "pause:" + pl.org + ":gateway_requests"
	pl.do(func(pipe redis.Pipeliner) { pipe.Set(context.Background(), pause, "1", time.Minute) })
	p, w := pl.watchedGateway()
	refusal := "NOPERM no"
	w.refusal.Store(&refusal)

	wantRefused(t, p.ProcessRequest(context.Background(), pl.request("r")), 0)
	w.refusal.Store(nil)
	p.places.restUntil.Store(0)
	wantRefused(t, p.ProcessRequest(context.Background(), pl.request("r")), 0)
	if pl.places() != 0 {
		t.Fatal("a paused organization's request took a place")
	}
}

// unanswered fails a whole step as go-redis does when the login is refused: no command
// was sent, and none has an error of its own.
type unanswered struct{ err error }

func (unanswered) DialHook(next redis.DialHook) redis.DialHook          { return next }
func (unanswered) ProcessHook(next redis.ProcessHook) redis.ProcessHook { return next }
func (u unanswered) ProcessPipelineHook(redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return func(context.Context, []redis.Cmder) error { return u.err }
}

func TestQuotaPlugin_APauseThatWasNotAskedForIsNoPermission(t *testing.T) {
	for _, err := range []error{
		replyError("WRONGPASS invalid username-password pair or user is disabled."),
		replyError("NOAUTH Authentication required."),
		replyError("LOADING Redis is loading the dataset in memory"),
		errors.New("connection reset"),
	} {
		rdb := redis.NewClient(&redis.Options{Addr: "127.0.0.1:1", MaxRetries: -1})
		rdb.AddHook(unanswered{err})
		t.Cleanup(func() { _ = rdb.Close() })
		for _, takesPlaces := range []bool{false, true} {
			p := New(rdb, true)
			if takesPlaces {
				p.places = &places{rdb: rdb}
			}
			rc := &models.RequestContext{RequestID: "r", Metadata: map[string]string{tenant.MetadataKeyOrgID: "org-1"}}
			if res := p.ProcessRequest(context.Background(), rc); res.Error == nil || res.Error.Code != "budget_state_unavailable" {
				t.Errorf("%v, places %t: %+v, want budget_state_unavailable", err, takesPlaces, res.Error)
			}
			if _, err := p.SpendPaused(context.Background(), "org-1"); err == nil {
				t.Errorf("%v: the spend guard takes it for no pause", err)
			}
		}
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
