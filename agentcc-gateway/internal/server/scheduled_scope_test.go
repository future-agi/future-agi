package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/scheduled"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// scheduledSyncPlugin runs a no-op key sync (the same keys again) from inside
// the pipeline, between the job's key binding and the auth plugin (priority 20).
type scheduledSyncPlugin struct {
	keys   func() *auth.KeyStore
	synced []auth.SyncedKey
	runs   int
}

func (*scheduledSyncPlugin) Name() string  { return "scheduled-sync" }
func (*scheduledSyncPlugin) Priority() int { return 15 }
func (p *scheduledSyncPlugin) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	p.runs++
	p.keys().SyncFromHashes(p.synced)
	return pipeline.ResultContinue()
}
func (*scheduledSyncPlugin) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

// A periodic key sync that changes nothing replaces the key objects while a job
// runs. The job still completes.
func TestScheduledJobCompletesAcrossANoOpKeySync(t *testing.T) {
	var f *scheduledExecutionFixture
	sync := &scheduledSyncPlugin{
		keys:   func() *auth.KeyStore { return f.srv.keyStore },
		synced: []auth.SyncedKey{{ID: "fixture-id", KeyHash: auth.HashKey(scheduledCreator), Metadata: map[string]string{"org_id": "alpha"}}},
	}
	f = newScheduledExecutionFixture(t, nil, sync)
	before := f.srv.keyStore.Get("fixture-id")
	id := f.submit(t, scheduledCreator, time.Second)
	f.wait(t)
	job, err := f.srv.handlers.scheduledStore.Get(id)
	if err != nil || job.Status != scheduled.StatusCompleted || job.Attempts != 1 || f.calls.Load() != 1 {
		t.Fatalf("job after a no-op key sync: %+v, %v, upstream calls %d", job, err, f.calls.Load())
	}
	if sync.runs == 0 || f.srv.keyStore.Get("fixture-id") == before {
		t.Fatal("the sync did not run or did not replace the key object; the test would prove nothing")
	}
}

// The same key and model request is accepted on the live path and as a
// scheduled job.
func TestLiveAndScheduledAcceptTheSameRestrictedKeyAndModel(t *testing.T) {
	f := newScheduledExecutionFixture(t, nil)
	k := f.srv.keyStore.Lookup(scheduledCreator)
	f.srv.keyStore.Update(k.ID, nil, nil, []string{"gpt-4o"}, nil, nil)

	live := f.request(http.MethodPost, "/v1/chat/completions", scheduledCreator, `{"model":"gpt-4o","messages":[{"role":"user","content":"test"}]}`)
	if live.Code != http.StatusOK {
		t.Fatalf("live request: status %d", live.Code)
	}
	id := f.submit(t, scheduledCreator, time.Second)
	f.wait(t)
	job, err := f.srv.handlers.scheduledStore.Get(id)
	if err != nil || job.Status != scheduled.StatusCompleted {
		t.Fatalf("scheduled job for the same key and model: %+v, %v", job, err)
	}

	// And both refuse a model outside the key's list.
	denied := f.request(http.MethodPost, "/v1/chat/completions", scheduledCreator, `{"model":"gpt-4o-mini","messages":[{"role":"user","content":"test"}]}`)
	if denied.Code != http.StatusForbidden {
		t.Fatalf("live request for a model outside the list: status %d, want 403", denied.Code)
	}
	if _, err := f.srv.executeScheduled(scheduledJobFor(f, `{"model":"gpt-4o-mini","messages":[{"role":"user","content":"test"}]}`)); err != scheduled.ErrNotAuthorized {
		t.Fatalf("scheduled run for a model outside the list: %v, want not authorized", err)
	}
}

func scheduledJobFor(f *scheduledExecutionFixture, request string) *scheduled.ScheduledJob {
	job := scheduledCreatorJob(f)
	job.Request = []byte(request)
	return job
}

// The inspection preflight and the handler use the same credential: the bound
// scheduled identity, never an Authorization header the replay might carry.
func TestInspectionPreflightUsesTheBoundScheduledIdentity(t *testing.T) {
	keys := auth.NewKeyStore(config.AuthConfig{Enabled: true, Keys: []config.AuthKeyConfig{
		{Key: "synthetic-header-key", Metadata: map[string]string{"org_id": "org-header"}},
	}})
	keys.LoadFromHashes([]auth.SyncedKey{{ID: "bound-id", KeyHash: auth.HashKey("synthetic-bound-key"), Metadata: map[string]string{"org_id": "org-bound"}}})
	ctx, ok := keys.BindScheduledKey(context.Background(), keys.Get("bound-id").ScheduledIdentity())
	if !ok {
		t.Fatal("bind failed")
	}
	r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{}`)).WithContext(ctx)
	r.Header.Set("Authorization", "Bearer synthetic-header-key")
	for _, mode := range []string{inspectionAuthMiddleware, inspectionAuthCatalog, inspectionAuthStored, inspectionAuthMCP} {
		key, authorization := inspectionCredential(r, mode, keys)
		if key == nil || key.ID != "bound-id" || authorization != "" {
			t.Errorf("mode %q: credential %v / %q, want the bound key and no header", mode, key, authorization)
		}
	}
}

func scopeFixture(t *testing.T, allowed ...string) context.Context {
	t.Helper()
	keys := auth.NewKeyStore(config.AuthConfig{Enabled: true})
	keys.LoadFromHashes([]auth.SyncedKey{{ID: "scope-id", KeyHash: auth.HashKey("synthetic-scope-key"), Models: allowed}})
	ctx, ok := keys.BindScheduledKey(context.Background(), keys.Get("scope-id").ScheduledIdentity())
	if !ok {
		t.Fatal("bind failed")
	}
	return ctx
}

// A routing or conditional model_override rewrites the upstream name of the
// requested model, and records that where it is applied. The key is checked
// against the logical model, as on the live path, so a key restricted to gpt-4o
// still runs a job routed to gpt-4o-prod.
func TestScheduledScopeChecksTheLogicalModelNotTheOverride(t *testing.T) {
	ctx := scopeFixture(t, "gpt-4o")
	routed := func() *models.RequestContext {
		rc := &models.RequestContext{Model: "gpt-4o", Provider: "openai", Request: &models.ChatCompletionRequest{Model: "gpt-4o-prod"}}
		rc.Flags.UpstreamOverride = models.UpstreamOverride{Logical: "gpt-4o", Upstream: "gpt-4o-prod"}
		return rc
	}
	if refusal := scheduledScopeRefusal(ctx, routed()); refusal != nil {
		t.Fatalf("a model_override of the requested model was refused: %v", refusal)
	}

	// Without that record, or with one for another name or for a logical model
	// the key does not grant, the name sent must be granted itself.
	for name, change := range map[string]func(*models.RequestContext){
		"no override recorded":         func(rc *models.RequestContext) { rc.Flags.UpstreamOverride = models.UpstreamOverride{} },
		"another name sent":            func(rc *models.RequestContext) { rc.Request.Model = "other-model" },
		"override of an ungranted one": func(rc *models.RequestContext) { rc.Flags.UpstreamOverride.Logical = "other-model" },
	} {
		rc := routed()
		change(rc)
		if refusal := scheduledScopeRefusal(ctx, rc); refusal == nil {
			t.Errorf("%s: the rewritten model was allowed", name)
		}
	}
}

// The model actually sent is always checked; nothing is inferred from the
// fallback success flag. A provider prefix stripped from the requested model is
// the same model.
func TestScheduledScopeStillChecksFallbacksAndTheRequestedModel(t *testing.T) {
	ctx := scopeFixture(t, "gpt-4o")

	for _, used := range []bool{false, true} {
		fallback := &models.RequestContext{Model: "gpt-4o", Provider: "openai", Request: &models.ChatCompletionRequest{Model: "other-model"}}
		fallback.Flags.FallbackUsed = used
		if refusal := scheduledScopeRefusal(ctx, fallback); refusal == nil {
			t.Fatalf("fallback flag %t: a model outside the key's list was sent", used)
		}
	}

	requested := &models.RequestContext{Model: "other-model", Provider: "openai", Request: &models.ChatCompletionRequest{Model: "other-model"}}
	if refusal := scheduledScopeRefusal(ctx, requested); refusal == nil {
		t.Fatal("a requested model outside the key's list was allowed")
	}

	prefixed := scopeFixture(t, "openai/gpt-4o")
	stripped := &models.RequestContext{Model: "openai/gpt-4o", Provider: "openai", Request: &models.ChatCompletionRequest{Model: "gpt-4o"}}
	if refusal := scheduledScopeRefusal(prefixed, stripped); refusal != nil {
		t.Fatalf("the requested model with its provider prefix stripped was refused: %v", refusal)
	}
}

// scheduledFallbackFixture runs scheduled jobs for gpt-4o whose provider
// answers 503. The org routes gpt-4o to chain on a second provider, which
// counts the calls it gets and records the model each was for. The submitting
// key is narrowed to allowed.
type scheduledFallbackFixture struct {
	*scheduledExecutionFixture
	primaryCalls, fallbackCalls atomic.Int32
	mu                          sync.Mutex
	fallbackModels              []string
}

func newScheduledFallbackFixture(t *testing.T, chain, allowed []string) *scheduledFallbackFixture {
	t.Helper()
	return newHeldScheduledFallbackFixture(t, chain, allowed, nil)
}

// newHeldScheduledFallbackFixture is newScheduledFallbackFixture whose primary,
// when hold is set, answers its 503 only once hold is freed.
func newHeldScheduledFallbackFixture(t *testing.T, chain, allowed []string, hold *scheduledHold) *scheduledFallbackFixture {
	t.Helper()
	fx := &scheduledFallbackFixture{}
	down := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet {
			fmt.Fprint(w, `{"data":[]}`)
			return
		}
		fx.primaryCalls.Add(1)
		if hold != nil {
			hold.wait(r)
		}
		w.WriteHeader(http.StatusServiceUnavailable)
	}))
	t.Cleanup(down.Close)
	if hold != nil {
		t.Cleanup(hold.free) // runs before down.Close: no handler is left blocked
	}
	backup := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet {
			fmt.Fprint(w, `{"data":[]}`)
			return
		}
		fx.fallbackCalls.Add(1)
		var body struct {
			Model string `json:"model"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		fx.mu.Lock()
		fx.fallbackModels = append(fx.fallbackModels, body.Model)
		fx.mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, `{"model":"backup-model","choices":[{"message":{"role":"assistant","content":"fallback answer"}}]}`)
	}))
	t.Cleanup(backup.Close)
	fallbackModels := []string{"other-model", "backup-model"}
	fx.scheduledExecutionFixture = newScheduledExecutionFixture(t, func(cfg *config.Config) {
		p := cfg.Providers["openai"]
		p.BaseURL = down.URL
		cfg.Providers["openai"] = p
		cfg.Providers["backup"] = config.ProviderConfig{APIFormat: "openai", APIKey: "fixture-operator-backup", BaseURL: backup.URL, Models: fallbackModels}
	})
	fx.srv.handlers.tenantStore.Set("alpha", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"openai": {Enabled: true, APIKey: "fixture-org-provider", Models: []string{"gpt-4o"}},
			"backup": {Enabled: true, APIKey: "fixture-org-backup", Models: fallbackModels},
		},
		Routing: &tenant.RoutingConfig{FallbackEnabled: true, ModelFallbacks: map[string][]string{"gpt-4o": chain}},
	})
	k := fx.srv.keyStore.Lookup(scheduledCreator)
	fx.srv.keyStore.Update(k.ID, nil, nil, allowed, nil, nil)
	return fx
}

func (fx *scheduledFallbackFixture) sentToFallback() []string {
	fx.mu.Lock()
	defer fx.mu.Unlock()
	return append([]string(nil), fx.fallbackModels...)
}

// The primary fails and the only fallback is a model the key does not grant:
// nothing reaches the fallback provider, and the run fails with the primary's
// own error, which stays retryable. Skipping an ungranted fallback does not
// refuse a job whose requested model is granted, so a transient primary
// failure does not use up its attempts. The run goes through the real handler
// and callModelFallbacks; no flag is set by hand.
func TestScheduledJobRefusedWhenOnlyFallbackIsNotGranted(t *testing.T) {
	fx := newScheduledFallbackFixture(t, []string{"other-model"}, []string{"gpt-4o"})
	_, err := fx.srv.executeScheduled(scheduledCreatorJob(fx.scheduledExecutionFixture))
	if err == nil {
		t.Fatal("scheduled run with only an ungranted fallback reported success")
	}
	if errors.Is(err, scheduled.ErrNotAuthorized) || errors.Is(err, scheduled.ErrRefusedByPolicy) || errors.Is(err, scheduled.ErrOutcomeUnknown) {
		t.Fatalf("scheduled run with only an ungranted fallback: %v, want the primary's retryable error", err)
	}
	if fx.primaryCalls.Load() == 0 {
		t.Fatal("the primary was never called; the fallback chain was not exercised")
	}
	if n := fx.fallbackCalls.Load(); n != 0 {
		t.Fatalf("the ungranted fallback provider was called %d times", n)
	}
}

// The same fixture with the fallback granted: the primary fails and the job
// completes on the fallback.
func TestScheduledJobRunsAGrantedFallback(t *testing.T) {
	fx := newScheduledFallbackFixture(t, []string{"other-model"}, []string{"gpt-4o", "other-model"})
	if _, err := fx.srv.executeScheduled(scheduledCreatorJob(fx.scheduledExecutionFixture)); err != nil {
		t.Fatalf("scheduled run with a granted fallback: %v", err)
	}
	if fx.primaryCalls.Load() == 0 {
		t.Fatal("the primary was never called; the fallback chain was not exercised")
	}
	if got := fx.sentToFallback(); len(got) != 1 || got[0] != "other-model" {
		t.Fatalf("fallback provider got %v, want one call for other-model", got)
	}
}

// An ungranted candidate is skipped, not sent, and the next granted one runs.
func TestScheduledJobSkipsAnUngrantedFallbackForAGrantedOne(t *testing.T) {
	fx := newScheduledFallbackFixture(t, []string{"other-model", "backup-model"}, []string{"gpt-4o", "backup-model"})
	if _, err := fx.srv.executeScheduled(scheduledCreatorJob(fx.scheduledExecutionFixture)); err != nil {
		t.Fatalf("scheduled run with a granted second fallback: %v", err)
	}
	if got := fx.sentToFallback(); len(got) != 1 || got[0] != "backup-model" {
		t.Fatalf("fallback provider got %v, want one call for backup-model only", got)
	}
}

// scheduledTargetUpstream is one provider-failover target. It counts the chat
// calls it gets and records the model each was for, and answers each with
// status, or with a completion when status is 200.
type scheduledTargetUpstream struct {
	url    string
	calls  atomic.Int32
	mu     sync.Mutex
	models []string
}

func newScheduledTargetUpstream(t *testing.T, status int) *scheduledTargetUpstream {
	t.Helper()
	u := &scheduledTargetUpstream{}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet {
			fmt.Fprint(w, `{"data":[]}`)
			return
		}
		u.calls.Add(1)
		var body struct {
			Model string `json:"model"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		u.mu.Lock()
		u.models = append(u.models, body.Model)
		u.mu.Unlock()
		if status != http.StatusOK {
			w.WriteHeader(status)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, `{"model":"gpt-4o","choices":[{"message":{"role":"assistant","content":"target answer"}}]}`)
	}))
	t.Cleanup(srv.Close)
	u.url = srv.URL
	return u
}

func (u *scheduledTargetUpstream) sent() []string {
	u.mu.Lock()
	defer u.mu.Unlock()
	return append([]string(nil), u.models...)
}

// newScheduledFailoverFixture routes gpt-4o to targets with provider failover
// on, preferring them in the order listed. Each target's provider is one of
// the org's own, with its own credentials, so the org-only key may use it.
// The submitting key is narrowed to gpt-4o and, when granted is not empty, to
// those providers.
func newScheduledFailoverFixture(t *testing.T, targets []config.RoutingTargetConfig, upstreams map[string]*scheduledTargetUpstream, granted []string) *scheduledExecutionFixture {
	t.Helper()
	f := newScheduledExecutionFixture(t, func(cfg *config.Config) {
		for id, u := range upstreams {
			cfg.Providers[id] = config.ProviderConfig{APIFormat: "openai", APIKey: "fixture-operator-" + id, BaseURL: u.url, Models: []string{"gpt-4o"}}
		}
		cfg.Routing.DefaultStrategy = "least-latency"
		cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"gpt-4o": targets}
		cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: len(targets)}
	})
	org := &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{}}
	for id := range upstreams {
		org.Providers[id] = &tenant.ProviderConfig{Enabled: true, APIKey: "fixture-org-" + id, Models: []string{"gpt-4o"}}
	}
	f.srv.handlers.tenantStore.Set("alpha", org)
	// Least latency then takes the targets in the order listed. Each seed is a
	// thousand times the one before, so samples recorded while the job runs
	// cannot reorder them.
	seed := time.Hour
	for _, target := range targets {
		f.srv.handlers.registry.Router().RecordLatency(target.Provider, seed)
		seed *= 1000
	}
	k := f.srv.keyStore.Lookup(scheduledCreator)
	f.srv.keyStore.Update(k.ID, nil, nil, []string{"gpt-4o"}, granted, nil)
	return f
}

// Provider failover skips a target whose provider the key does not grant,
// without calling it, and goes on to the next target. The first target fails
// with 503, the second is not granted, and the third serves the job.
func TestScheduledFailoverSkipsAnUngrantedTargetForALaterGrantedOne(t *testing.T) {
	first := newScheduledTargetUpstream(t, http.StatusServiceUnavailable)
	ungranted := newScheduledTargetUpstream(t, http.StatusOK)
	third := newScheduledTargetUpstream(t, http.StatusOK)
	f := newScheduledFailoverFixture(t,
		[]config.RoutingTargetConfig{{Provider: "sched-a"}, {Provider: "sched-b"}, {Provider: "sched-c"}},
		map[string]*scheduledTargetUpstream{"sched-a": first, "sched-b": ungranted, "sched-c": third},
		[]string{"sched-a", "sched-c"})
	out, err := f.srv.executeScheduled(scheduledCreatorJob(f))
	if err != nil {
		t.Fatalf("scheduled run with a granted later target: %v", err)
	}
	if !strings.Contains(string(out), "target answer") {
		t.Fatal("the job's result is not the third target's answer")
	}
	if first.calls.Load() == 0 {
		t.Fatal("the first target was never called; failover was not exercised")
	}
	if n := ungranted.calls.Load(); n != 0 {
		t.Fatalf("the ungranted target was called %d times", n)
	}
	if n := third.calls.Load(); n != 1 {
		t.Fatalf("the third target was called %d times, want 1", n)
	}
}

// A key limited to gpt-4o runs a job whose route overrides gpt-4o to the
// provider's own name for it, gpt-4o-prod, which the key does not list. The job
// completes and the upstream is sent gpt-4o-prod. The run goes through the
// real handler and provider failover; no override is set by hand.
func TestScheduledJobRunsARouteOverrideOfAGrantedModel(t *testing.T) {
	routed := newScheduledTargetUpstream(t, http.StatusOK)
	spare := newScheduledTargetUpstream(t, http.StatusOK)
	f := newScheduledFailoverFixture(t,
		[]config.RoutingTargetConfig{{Provider: "sched-a", ModelOverride: "gpt-4o-prod"}, {Provider: "sched-b", ModelOverride: "gpt-4o-prod"}},
		map[string]*scheduledTargetUpstream{"sched-a": routed, "sched-b": spare},
		nil)
	if k := f.srv.keyStore.Lookup(scheduledCreator); k.CanAccessModel("gpt-4o-prod") {
		t.Fatal("the key grants gpt-4o-prod itself; the test would prove nothing")
	}
	out, err := f.srv.executeScheduled(scheduledCreatorJob(f))
	if err != nil {
		t.Fatalf("scheduled run routed to gpt-4o-prod: %v", err)
	}
	if !strings.Contains(string(out), "target answer") {
		t.Fatal("the job's result is not the routed target's answer")
	}
	if got := routed.sent(); len(got) != 1 || got[0] != "gpt-4o-prod" {
		t.Fatalf("routed target got %v, want one call for gpt-4o-prod", got)
	}
	if n := spare.calls.Load(); n != 0 {
		t.Fatalf("the second target was called %d times", n)
	}
}

// scheduledHold keeps a provider call in flight: started is closed when the
// first call arrives, and every call is answered only once the hold is freed.
// A test changes the key in between, so the change is ordered after the
// primary call starts and before any fallback, with no timing involved.
type scheduledHold struct {
	started, release  chan struct{}
	arrived, released sync.Once
}

func newScheduledHold() *scheduledHold {
	return &scheduledHold{started: make(chan struct{}), release: make(chan struct{})}
}

func (h *scheduledHold) wait(r *http.Request) {
	h.arrived.Do(func() { close(h.started) })
	select {
	case <-h.release:
	case <-r.Context().Done():
	}
}

func (h *scheduledHold) free() { h.released.Do(func() { close(h.release) }) }

// newScheduledHeldUpstream is a provider-failover target whose calls are held
// by hold and then answered with 503.
func newScheduledHeldUpstream(t *testing.T, hold *scheduledHold) *scheduledTargetUpstream {
	t.Helper()
	u := &scheduledTargetUpstream{}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet {
			fmt.Fprint(w, `{"data":[]}`)
			return
		}
		u.calls.Add(1)
		hold.wait(r)
		w.WriteHeader(http.StatusServiceUnavailable)
	}))
	t.Cleanup(srv.Close)
	t.Cleanup(hold.free) // runs before srv.Close: no handler is left blocked
	u.url = srv.URL
	return u
}

// runScheduledHeld runs the job for the submitting key, waits until its
// primary call is in flight, applies change to the key, and only then lets the
// primary answer. It returns the run's error.
func runScheduledHeld(t *testing.T, f *scheduledExecutionFixture, hold *scheduledHold, change func(keys *auth.KeyStore, id string)) error {
	t.Helper()
	job := scheduledCreatorJob(f)
	id := f.srv.keyStore.Lookup(scheduledCreator).ID
	done := make(chan error, 1)
	go func() {
		_, err := f.srv.executeScheduled(job)
		done <- err
	}()
	select {
	case <-hold.started:
	case err := <-done:
		t.Fatalf("the run ended before its primary call started: %v", err)
	}
	if change != nil {
		change(f.srv.keyStore, id)
	}
	hold.free()
	return <-done
}

// The key is read again at every candidate and every dispatch, not used as it
// was bound at the start of the run. The primary call starts, then the key is
// revoked or narrowed so it no longer grants the fallback, and only then does
// the primary fail. Nothing reaches the fallback provider. A revoked key
// refuses the job as not authorized; a narrowed one skips the fallback, and
// the run fails with the primary's own error, which stays retryable. With the
// key unchanged the same run completes on the fallback, so the zero counts
// are not an artefact of the fixture.
func TestScheduledFallbackUsesTheKeyAsItIsNow(t *testing.T) {
	for _, tc := range []struct {
		name   string
		change func(keys *auth.KeyStore, id string)
		want   string // "completed", "not authorized" or "retryable"
	}{
		{name: "unchanged", want: "completed"},
		{name: "revoked", change: func(keys *auth.KeyStore, id string) { keys.Revoke(id) }, want: "not authorized"},
		{name: "models narrowed", change: func(keys *auth.KeyStore, id string) {
			keys.Update(id, nil, nil, []string{"gpt-4o"}, nil, nil)
		}, want: "retryable"},
		{name: "providers narrowed", change: func(keys *auth.KeyStore, id string) {
			keys.Update(id, nil, nil, nil, []string{"openai"}, nil)
		}, want: "retryable"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			hold := newScheduledHold()
			fx := newHeldScheduledFallbackFixture(t, []string{"other-model"}, []string{"gpt-4o", "other-model"}, hold)
			err := runScheduledHeld(t, fx.scheduledExecutionFixture, hold, tc.change)
			if fx.primaryCalls.Load() == 0 {
				t.Fatal("the primary was never called; the fallback chain was not exercised")
			}
			got := fx.sentToFallback()
			switch tc.want {
			case "completed":
				if err != nil || len(got) != 1 || got[0] != "other-model" {
					t.Fatalf("unchanged key: %v, fallback provider got %v; want completion with one call for other-model", err, got)
				}
				return
			case "not authorized":
				if !errors.Is(err, scheduled.ErrNotAuthorized) {
					t.Fatalf("key revoked while the primary was in flight: %v, want not authorized", err)
				}
			default:
				if err == nil || errors.Is(err, scheduled.ErrNotAuthorized) || errors.Is(err, scheduled.ErrRefusedByPolicy) || errors.Is(err, scheduled.ErrOutcomeUnknown) {
					t.Fatalf("key narrowed while the primary was in flight: %v, want the primary's retryable error", err)
				}
			}
			if n := fx.fallbackCalls.Load(); n != 0 {
				t.Fatalf("the fallback provider was called %d times (models %v) after the key stopped granting it", n, got)
			}
		})
	}
}

// The same on provider failover: the first target's call starts, the key is
// revoked, and the first target then fails. The second target is not called
// and the job is refused as not authorized. With the key unchanged the second
// target serves the job.
func TestScheduledFailoverStopsWhenTheKeyIsRevokedMidRun(t *testing.T) {
	for _, revoke := range []bool{false, true} {
		t.Run(fmt.Sprintf("revoked=%t", revoke), func(t *testing.T) {
			hold := newScheduledHold()
			first := newScheduledHeldUpstream(t, hold)
			second := newScheduledTargetUpstream(t, http.StatusOK)
			f := newScheduledFailoverFixture(t,
				[]config.RoutingTargetConfig{{Provider: "sched-a"}, {Provider: "sched-b"}},
				map[string]*scheduledTargetUpstream{"sched-a": first, "sched-b": second},
				nil)
			var change func(keys *auth.KeyStore, id string)
			if revoke {
				change = func(keys *auth.KeyStore, id string) { keys.Revoke(id) }
			}
			err := runScheduledHeld(t, f, hold, change)
			if first.calls.Load() == 0 {
				t.Fatal("the first target was never called; failover was not exercised")
			}
			if !revoke {
				if err != nil || second.calls.Load() != 1 {
					t.Fatalf("unchanged key: %v, second target calls %d; want completion on the second target", err, second.calls.Load())
				}
				return
			}
			if !errors.Is(err, scheduled.ErrNotAuthorized) {
				t.Fatalf("key revoked while the first target was in flight: %v, want not authorized", err)
			}
			if n := second.calls.Load(); n != 0 {
				t.Fatalf("the second target was called %d times after the key was revoked", n)
			}
		})
	}
}

// A job whose requested model, or the provider that serves it, the key does
// not grant ends through the scheduler as not authorized on its first attempt,
// although attempts remain, and no provider is called: neither the primary nor
// the fallback, which the key does grant in the model case.
func TestScheduledJobWithAnUngrantedPrimaryIsTerminalWithNoUpstreamCall(t *testing.T) {
	for name, narrow := range map[string]func(keys *auth.KeyStore, id string){
		"model": func(keys *auth.KeyStore, id string) {
			keys.Update(id, nil, nil, []string{"other-model"}, nil, nil)
		},
		"provider": func(keys *auth.KeyStore, id string) {
			keys.Update(id, nil, nil, nil, []string{"backup"}, nil)
		},
	} {
		t.Run(name, func(t *testing.T) {
			fx := newScheduledFallbackFixture(t, []string{"other-model"}, nil)
			narrow(fx.srv.keyStore, fx.srv.keyStore.Lookup(scheduledCreator).ID)
			id := fx.submit(t, scheduledCreator, time.Second)
			fx.wait(t)
			job, err := fx.srv.handlers.scheduledStore.Get(id)
			if err != nil {
				t.Fatal(err)
			}
			if job.MaxAttempts < 2 {
				t.Fatalf("max attempts %d leaves no room for a retry; the test would prove nothing", job.MaxAttempts)
			}
			if job.Status != scheduled.StatusFailed || job.Error != scheduled.ErrNotAuthorized.Error() || job.Attempts != 1 || job.Response != nil {
				t.Fatalf("job for an ungranted primary: status %q, error %q, attempts %d; want failed, not authorized, 1 attempt", job.Status, job.Error, job.Attempts)
			}
			if p, b := fx.primaryCalls.Load(), fx.fallbackCalls.Load(); p != 0 || b != 0 {
				t.Fatalf("upstream calls: primary %d, fallback %d; want none", p, b)
			}
		})
	}
}
