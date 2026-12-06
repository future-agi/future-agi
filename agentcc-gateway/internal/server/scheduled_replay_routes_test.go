package server

import (
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	cacheplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cache"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/scheduled"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// installCountingMirror replaces the handlers' traffic mirror with one whose
// only rule mirrors every model ("*") to target, sending it targetModel, and
// returns the number of mirror lookups. A request is looked up synchronously,
// before the mirror's goroutine starts, and only once its rule matched, so
// the count is exact as soon as the request has returned.
func installCountingMirror(f *scheduledExecutionFixture, target, targetModel string) *atomic.Int32 {
	lookups := new(atomic.Int32)
	m := routing.NewMirror(config.MirrorConfig{Enabled: true, Rules: []config.MirrorRule{
		{SourceModel: "*", TargetProvider: target, TargetModel: targetModel, SampleRate: 1},
	}}, func(id string) (routing.MirrorProvider, bool) {
		lookups.Add(1)
		return f.srv.handlers.registry.GetProvider(id)
	})
	m.ShareSlots(f.srv.handlers.mirrorSlots)
	f.srv.handlers.mirror.Store(m)
	return lookups
}

// A scheduled replay is never mirrored. The internal key grants sched-g, the
// route's only target, and sched-f, the model fallback's provider; the mirror
// rule sends every model to sched-m, which the key does not grant. An
// internal key is not limited to its org's providers, so before this rule its
// replay was mirrored to sched-m. The job runs twice: the first run is served
// by sched-g and the second, identical, from the cache (sched-g is not called
// again). Neither is mirrored. The live control with the same key is mirrored
// both when served by sched-g and when served from the cache, so the mirror
// and the cache-hit path are live in this fixture; and sched-m then receives
// exactly the two live mirrors.
func TestScheduledReplayIsNeverMirrored(t *testing.T) {
	g := newScheduledTargetUpstream(t, http.StatusOK)
	fb := newScheduledTargetUpstream(t, http.StatusOK)
	shadow := newScheduledTargetUpstream(t, http.StatusOK)
	f := newScheduledExecutionFixture(t, func(cfg *config.Config) {
		cfg.Providers["sched-g"] = config.ProviderConfig{APIFormat: "openai", APIKey: "fixture-operator-sched-g", BaseURL: g.url, Models: []string{"gpt-4o"}}
		cfg.Providers["sched-f"] = config.ProviderConfig{APIFormat: "openai", APIKey: "fixture-operator-sched-f", BaseURL: fb.url, Models: []string{"model-f"}}
		cfg.Providers["sched-m"] = config.ProviderConfig{APIFormat: "openai", APIKey: "fixture-operator-sched-m", BaseURL: shadow.url, Models: []string{"model-m"}}
		cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"gpt-4o": {{Provider: "sched-g"}}}
		cfg.Routing.ModelFallbacks = map[string][]string{"gpt-4o": {"model-f"}}
	}, cacheplugin.New(cache.NewMemoryBackend(cache.NewStore(100)), time.Minute))
	lookups := installCountingMirror(f, "sched-m", "model-m")
	job := scheduledInternalJob(t, f, "gpt-4o", []string{"sched-g", "sched-f"})
	// Caching is opt-in per organization; the organization still has no
	// providers of its own.
	f.srv.handlers.tenantStore.Set("alpha", &tenant.OrgConfig{Cache: &tenant.CacheConfig{Enabled: true}})

	for run, want := range []int32{1, 1} {
		out, err := f.srv.executeScheduled(job)
		if err != nil || !strings.Contains(string(out), "target answer") {
			t.Fatalf("scheduled run %d: %v; want sched-g's answer", run+1, err)
		}
		if n := g.calls.Load(); n != want {
			t.Fatalf("after scheduled run %d sched-g was called %d times, want %d (the second run must be a cache hit, or the test would prove nothing)", run+1, n, want)
		}
		if n := lookups.Load(); n != 0 {
			t.Fatalf("scheduled run %d was mirrored (%d mirror lookups)", run+1, n)
		}
	}

	// Live control: a distinct prompt, so the first request is served by
	// sched-g and the second from the cache. Both are mirrored.
	live := `{"model":"gpt-4o","messages":[{"role":"user","content":"live control"}]}`
	for i, want := range []int32{2, 2} {
		if w := f.request(http.MethodPost, "/v1/chat/completions", scheduledPeer, live); w.Code != http.StatusOK {
			t.Fatalf("live request %d: status %d", i+1, w.Code)
		}
		if n := g.calls.Load(); n != want {
			t.Fatalf("after live request %d sched-g was called %d times, want %d", i+1, n, want)
		}
		if n := lookups.Load(); n != int32(i+1) {
			t.Fatalf("after live request %d there were %d mirror lookups, want %d: the live control is not mirrored and the test would prove nothing", i+1, n, i+1)
		}
	}

	deadline := time.Now().Add(5 * time.Second)
	for len(shadow.sent()) < 2 && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	if got := shadow.sent(); len(got) != 2 || got[0] != "model-m" || got[1] != "model-m" {
		t.Fatalf("sched-m received %v; want the two live mirrors of model-m only", got)
	}
	if a, o := fb.calls.Load(), f.calls.Load(); a != 0 || o != 0 {
		t.Fatalf("upstream calls: fallback %d, other %d; want none", a, o)
	}
}

// With provider failover on, a scheduled job that resolution sends to the
// model map's provider is served there. gpt-4o routes to sched-a and sched-b,
// both unhealthy, and the model map names sched-g, which is not a target;
// there is no model fallback. Resolution finds no target to pick and goes to
// sched-g (whether the key grants only sched-g, so both targets are excluded,
// or all three, so nothing is). Failover would only re-pick among sched-a and
// sched-b and fail as unavailable; the job is instead dispatched to sched-g,
// which is sent gpt-4o once, and neither target is called.
func TestScheduledModelMapProviderServesUnderProviderFailover(t *testing.T) {
	for _, tc := range []struct {
		name    string
		granted []string
	}{
		{name: "only the model map provider granted", granted: []string{"sched-g"}},
		{name: "every provider granted", granted: []string{"sched-a", "sched-b", "sched-g"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			a := newScheduledTargetUpstream(t, http.StatusOK)
			b := newScheduledTargetUpstream(t, http.StatusOK)
			g := newScheduledTargetUpstream(t, http.StatusOK)
			f := newScheduledRoutingFixture(t, "round-robin",
				[]config.RoutingTargetConfig{{Provider: "sched-a"}, {Provider: "sched-b"}},
				map[string]*scheduledTargetUpstream{"sched-a": a, "sched-b": b, "sched-g": g},
				func(cfg *config.Config) {
					cfg.ModelMap = map[string]string{"gpt-4o": "sched-g"}
					cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2}
				})
			if fo := f.srv.handlers.effectiveFailover(nil); fo == nil || !fo.IsEnabled() || !f.srv.handlers.registry.Router().HasTargets("gpt-4o") {
				t.Fatal("provider failover is not on for gpt-4o; the test would prove nothing")
			}
			f.srv.handlers.registry.Router().SetHealthy("sched-a", false)
			f.srv.handlers.registry.Router().SetHealthy("sched-b", false)
			out, err := f.srv.executeScheduled(scheduledInternalJob(t, f, "gpt-4o", tc.granted))
			if err != nil || !strings.Contains(string(out), "target answer") {
				t.Fatalf("scheduled run: %v; want sched-g's answer", err)
			}
			if got := g.sent(); len(got) != 1 || got[0] != "gpt-4o" {
				t.Fatalf("sched-g got %v; want one call for gpt-4o", got)
			}
			if x, y, o := a.calls.Load(), b.calls.Load(), f.calls.Load(); x != 0 || y != 0 || o != 0 {
				t.Fatalf("upstream calls: sched-a %d, sched-b %d, other %d; want none", x, y, o)
			}
		})
	}
}

// gpt-4o routes only to targets the key does not grant, all healthy, and the
// model map names sched-g, which the key grants and which is not a target.
// With the targets excluded, resolution succeeds, but only through the model
// map's lookup; resolution with nothing excluded picks an ungranted target.
// The handler's resolution is refused with 403, classified as not
// authorized, and the job fails on its first attempt, though attempts remain,
// with nothing sent to any provider. With failover on (which needs two
// targets) the refusal comes before dispatch, so the job is not dispatched to
// sched-g directly either.
func TestScheduledHealthyUngrantedPickWithAGrantedModelMapProviderIsTerminal(t *testing.T) {
	for _, tc := range []struct {
		name     string
		targets  []config.RoutingTargetConfig
		failover bool
	}{
		{name: "one target, failover off", targets: []config.RoutingTargetConfig{{Provider: "sched-u"}}},
		{name: "two targets, failover on", targets: []config.RoutingTargetConfig{{Provider: "sched-u"}, {Provider: "sched-v"}}, failover: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			u := newScheduledTargetUpstream(t, http.StatusOK)
			v := newScheduledTargetUpstream(t, http.StatusOK)
			g := newScheduledTargetUpstream(t, http.StatusOK)
			f := newScheduledRoutingFixture(t, "round-robin", tc.targets,
				map[string]*scheduledTargetUpstream{"sched-u": u, "sched-v": v, "sched-g": g},
				func(cfg *config.Config) {
					cfg.ModelMap = map[string]string{"gpt-4o": "sched-g"}
					if tc.failover {
						cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2}
					}
				})
			excluded := map[string]bool{}
			var targets []string
			for _, target := range tc.targets {
				excluded[target.Provider] = true
				targets = append(targets, target.Provider)
			}
			result, unrestricted, err := f.srv.handlers.registry.ResolveForScopeWithUnrestricted("gpt-4o", excluded, nil)
			if err != nil || result.Provider.ID() != "sched-g" || result.StrategyName != "" || !result.ModelMapAfterRouting {
				t.Fatalf("resolution with the targets excluded: %+v, %v; want sched-g through the model map, or the test would prove nothing", result, err)
			}
			if !slices.Equal(unrestricted.Picks, targets) {
				t.Fatalf("unrestricted picks %v; want the healthy targets %v, or the test would prove nothing", unrestricted.Picks, targets)
			}

			_, _, resErr := scheduledResolution(t, f, []string{"sched-g"}, nil)
			w := httptest.NewRecorder()
			models.WriteErrorFromError(w, resErr)
			if got := scheduledRefusal(w); w.Code != http.StatusForbidden || got != scheduled.ErrNotAuthorized {
				t.Fatalf("resolution refusal written as %d and classified as %v; want 403, not authorized", w.Code, got)
			}

			scheduledInternalKey(t, f, []string{"sched-g"})
			id := f.submit(t, scheduledPeer, time.Second)
			f.wait(t)
			job, err := f.srv.handlers.scheduledStore.Get(id)
			if err != nil {
				t.Fatal(err)
			}
			if job.MaxAttempts < 2 {
				t.Fatalf("max attempts %d leaves no room for a retry; the test would prove nothing", job.MaxAttempts)
			}
			if job.Status != scheduled.StatusFailed || job.Error != scheduled.ErrNotAuthorized.Error() || job.Attempts != 1 || job.Response != nil {
				t.Fatalf("status %q, error %q, attempts %d; want failed, not authorized, 1 attempt", job.Status, job.Error, job.Attempts)
			}
			if a, b, c, o := u.calls.Load(), v.calls.Load(), g.calls.Load(), f.calls.Load(); a != 0 || b != 0 || c != 0 || o != 0 {
				t.Fatalf("upstream calls: sched-u %d, sched-v %d, sched-g %d, other %d; want none", a, b, c, o)
			}
		})
	}
}
