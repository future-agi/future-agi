package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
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
	f.srv.keyStore.Update(k.ID, nil, nil, []string{"gpt-4o"}, nil, nil, "")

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
		key, authorization, _ := inspectionCredential(r, mode, keys)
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
// requested model, and records that where it is applied. As on the live path,
// the key must grant both the logical model and the rewritten target model.
func TestScheduledScopeChecksTheLogicalModelNotTheOverride(t *testing.T) {
	routed := func() *models.RequestContext {
		rc := &models.RequestContext{Model: "gpt-4o", Provider: "openai", Request: &models.ChatCompletionRequest{Model: "gpt-4o-prod"}}
		rc.Flags.UpstreamOverride = models.UpstreamOverride{Logical: "gpt-4o", Upstream: "gpt-4o-prod"}
		return rc
	}
	if refusal := scheduledScopeRefusal(scopeFixture(t, "gpt-4o"), routed()); refusal == nil {
		t.Fatal("a model_override outside the key's model list was allowed")
	}
	ctx := scopeFixture(t, "gpt-4o", "gpt-4o-prod")
	if refusal := scheduledScopeRefusal(ctx, routed()); refusal != nil {
		t.Fatalf("a granted model_override of the requested model was refused: %v", refusal)
	}

	// Without a grant for the name sent, or when the recorded override is for a
	// logical model the key does not grant, dispatch is refused.
	for name, change := range map[string]func(*models.RequestContext){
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
		cfg.Routing.AccessGroups = config.AccessGroupsConfig{
			"wide":                 {Models: []string{"gpt-4o", "other-model", "backup-model"}},
			"primary-only":         {Models: []string{"gpt-4o"}},
			"primary-and-fallback": {Models: []string{"gpt-4o", "other-model"}},
		}
	})
	fx.srv.handlers.tenantStore.Set("alpha", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"openai": {Enabled: true, APIKey: "fixture-org-provider", Models: []string{"gpt-4o"}},
			"backup": {Enabled: true, APIKey: "fixture-org-backup", Models: fallbackModels},
		},
		Routing: &tenant.RoutingConfig{FallbackEnabled: true, ModelFallbacks: map[string][]string{"gpt-4o": chain}},
	})
	k := fx.srv.keyStore.Lookup(scheduledCreator)
	fx.srv.keyStore.Update(k.ID, nil, nil, allowed, nil, nil, "")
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
func TestScheduledJobSkipsTheOnlyUngrantedFallbackAndStaysRetryable(t *testing.T) {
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
		u.recordCall(r)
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

func (u *scheduledTargetUpstream) recordCall(r *http.Request) {
	u.calls.Add(1)
	var body struct {
		Model string `json:"model"`
	}
	_ = json.NewDecoder(r.Body).Decode(&body)
	u.mu.Lock()
	u.models = append(u.models, body.Model)
	u.mu.Unlock()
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
func newScheduledFailoverFixture(t *testing.T, targets []config.RoutingTargetConfig, upstreams map[string]*scheduledTargetUpstream, granted []string, configure ...func(*config.Config)) *scheduledExecutionFixture {
	t.Helper()
	f := newScheduledExecutionFixture(t, func(cfg *config.Config) {
		for id, u := range upstreams {
			cfg.Providers[id] = config.ProviderConfig{APIFormat: "openai", APIKey: "fixture-operator-" + id, BaseURL: u.url, Models: []string{"gpt-4o"}}
		}
		cfg.Routing.DefaultStrategy = "least-latency"
		cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"gpt-4o": targets}
		cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: len(targets)}
		for _, c := range configure {
			c(cfg)
		}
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
	f.srv.keyStore.Update(k.ID, nil, nil, []string{"gpt-4o"}, granted, nil, "")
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

// A key limited to gpt-4o cannot run a job whose route overrides gpt-4o to
// gpt-4o-prod unless the key also grants gpt-4o-prod. Once the key grants the
// override target, the job completes and the upstream is sent gpt-4o-prod.
func TestScheduledJobRunsARouteOverrideOfAGrantedModel(t *testing.T) {
	routed := newScheduledTargetUpstream(t, http.StatusOK)
	spare := newScheduledTargetUpstream(t, http.StatusOK)
	f := newScheduledFailoverFixture(t,
		[]config.RoutingTargetConfig{{Provider: "sched-a", ModelOverride: "gpt-4o-prod"}, {Provider: "sched-b", ModelOverride: "gpt-4o-prod"}},
		map[string]*scheduledTargetUpstream{"sched-a": routed, "sched-b": spare},
		nil)
	k := f.srv.keyStore.Lookup(scheduledCreator)
	if k.CanAccessModel("gpt-4o-prod") {
		t.Fatal("the key grants gpt-4o-prod itself; the test would prove nothing")
	}
	if _, err := f.srv.executeScheduled(scheduledCreatorJob(f)); !errors.Is(err, scheduled.ErrNotAuthorized) {
		t.Fatalf("scheduled run routed to ungranted gpt-4o-prod: err=%v, want not authorized", err)
	}
	if a, b := routed.calls.Load(), spare.calls.Load(); a != 0 || b != 0 {
		t.Fatalf("ungranted model_override reached upstream: sched-a=%d sched-b=%d", a, b)
	}

	f.srv.keyStore.Update(k.ID, nil, nil, []string{"gpt-4o", "gpt-4o-prod"}, nil, nil)
	out, err := f.srv.executeScheduled(scheduledCreatorJob(f))
	if err != nil {
		t.Fatalf("scheduled run routed to granted gpt-4o-prod: %v", err)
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
		u.recordCall(r)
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
	regroup := func(group string) func(*auth.KeyStore, string) {
		return func(keys *auth.KeyStore, id string) {
			setScheduledTestMetadata(keys, id, map[string]string{"access_groups": group})
		}
	}
	for _, tc := range []struct {
		name   string
		change func(keys *auth.KeyStore, id string)
		want   string // "completed", "not authorized" or "retryable"
	}{
		{name: "unchanged", want: "completed"},
		{name: "access groups narrowed", change: regroup("primary-only"), want: "retryable"},
		{name: "access groups narrowed with fallback still granted", change: regroup("primary-and-fallback"), want: "completed"},
		{name: "revoked", change: func(keys *auth.KeyStore, id string) { keys.Revoke(id) }, want: "not authorized"},
		{name: "models narrowed", change: func(keys *auth.KeyStore, id string) {
			keys.Update(id, nil, nil, []string{"gpt-4o"}, nil, nil, "")
		}, want: "retryable"},
		{name: "providers narrowed", change: func(keys *auth.KeyStore, id string) {
			keys.Update(id, nil, nil, nil, []string{"openai"}, nil, "")
		}, want: "retryable"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			hold := newScheduledHold()
			fx := newHeldScheduledFallbackFixture(t, []string{"other-model"}, []string{"gpt-4o", "other-model"}, hold)
			regroup("wide")(fx.srv.keyStore, fx.srv.keyStore.Lookup(scheduledCreator).ID)
			err := runScheduledHeld(t, fx.scheduledExecutionFixture, hold, tc.change)
			if fx.primaryCalls.Load() == 0 {
				t.Fatal("the primary was never called; the fallback chain was not exercised")
			}
			got := fx.sentToFallback()
			switch tc.want {
			case "completed":
				if err != nil || len(got) != 1 || got[0] != "other-model" {
					t.Fatalf("%v, fallback provider got %v; want completion with one call for other-model", err, got)
				}
				return
			case "not authorized":
				if !errors.Is(err, scheduled.ErrNotAuthorized) {
					t.Fatalf("key revoked while the primary was in flight: %v, want not authorized", err)
				}
			default:
				if err == nil || err.Error() != "scheduled completion failed with status 502" {
					t.Fatalf("key narrowed while the primary was in flight: %v, want the primary's retryable 502", err)
				}
			}
			if n := fx.fallbackCalls.Load(); n != 0 {
				t.Fatalf("the fallback provider was called %d times (models %v) after the key stopped granting it", n, got)
			}
		})
	}
}

// A group change after candidate selection is a dispatch refusal, not a skip.
func TestScheduledFallbackRechecksGroupsBetweenSelectionAndDispatch(t *testing.T) {
	fx := newScheduledFallbackFixture(t, []string{"other-model"}, nil)
	h, keys := fx.srv.handlers, fx.srv.keyStore
	k := keys.Lookup(scheduledCreator)
	setScheduledTestMetadata(keys, k.ID, map[string]string{"access_groups": "wide"})
	ctx, ok := keys.BindScheduledKey(context.Background(), k.ScheduledIdentity())
	if !ok {
		t.Fatal("bind failed")
	}
	rc := &models.RequestContext{
		Model:    "gpt-4o",
		Provider: "openai",
		Request:  &models.ChatCompletionRequest{Model: "gpt-4o"},
		Metadata: map[string]string{"org_id": "alpha", "key_access_groups": "wide"},
	}
	org := h.tenantStore.Get("alpha")
	h.applyOrgRoutingOverrides(org, rc)
	h.fixFallbackRoute(rc)
	err := h.callModelFallbacks(ctx, rc, org, rc.Model, errors.New("primary unavailable"), true, func(p providers.Provider) error {
		setScheduledTestMetadata(keys, k.ID, map[string]string{"access_groups": "primary-only"})
		return h.dispatchChat(ctx, httptest.NewRecorder(), rc, p)
	})
	if keys.Get(k.ID).Metadata["access_groups"] != "primary-only" {
		t.Fatal("the fallback was not selected and regrouped before dispatch")
	}
	var refusal *models.APIError
	if !errors.As(err, &refusal) || refusal.Status != http.StatusForbidden || refusal.Message != scheduled.ErrNotAuthorized.Error() {
		t.Fatalf("dispatch after selection: %v, want not authorized", err)
	}
	if n := fx.fallbackCalls.Load(); n != 0 {
		t.Fatalf("fallback provider got %d calls after its model grant was removed", n)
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

// All targets serve the requested model. Granting only the first provider
// isolates the target-admission group check from provider exclusion: if the
// requested model's group grant is removed during the first call, admission of
// the second target must reject the job immediately rather than excluding the
// target and letting the first target's retryable error requeue the job.
func TestScheduledFailoverLosingRequestedModelGroupIsTerminal(t *testing.T) {
	hold := newScheduledHold()
	defer hold.free()
	first := newScheduledHeldUpstream(t, hold)
	second := newScheduledTargetUpstream(t, http.StatusOK)
	f := newScheduledFailoverFixture(t,
		[]config.RoutingTargetConfig{{Provider: "sched-a"}, {Provider: "sched-b"}},
		map[string]*scheduledTargetUpstream{"sched-a": first, "sched-b": second},
		[]string{"sched-a"}, func(cfg *config.Config) {
			cfg.Routing.Retry.Enabled = false
			cfg.Routing.AccessGroups["primary"] = config.AccessGroupConfig{Models: []string{"gpt-4o"}}
		})
	keys := f.srv.keyStore
	keyID := keys.Lookup(scheduledCreator).ID
	setScheduledTestMetadata(keys, keyID, map[string]string{"access_groups": "primary"})
	id := f.submit(t, scheduledCreator, time.Second)
	select {
	case <-hold.started:
	case <-time.After(10 * time.Second):
		t.Fatal("the first target was never called")
	}
	setScheduledTestMetadata(keys, keyID, map[string]string{"access_groups": "mini-only"})
	hold.free()
	f.wait(t)

	job, err := f.srv.handlers.scheduledStore.Get(id)
	if err != nil {
		t.Fatal(err)
	}
	if job.MaxAttempts < 2 {
		t.Fatal("the scheduler must have a retry available")
	}
	if job.Status != scheduled.StatusFailed || job.Error != scheduled.ErrNotAuthorized.Error() || job.Attempts != 1 {
		t.Fatalf("job after group change: status %q, error %q, attempts %d; want failed, not authorized, 1 attempt", job.Status, job.Error, job.Attempts)
	}
	if a, b := first.calls.Load(), second.calls.Load(); a != 1 || b != 0 {
		t.Fatalf("target calls after group change: first %d, second %d; want 1 and 0", a, b)
	}
}

// A recovered target serving the requested model needs only that model's grant,
// even when resolution selected a model fallback for the same job.
func TestScheduledFailoverToPrimaryOverrideAfterFallbackGroupLoss(t *testing.T) {
	hold := newScheduledHold()
	defer hold.free()
	first := newScheduledHeldUpstream(t, hold)
	primary := newScheduledTargetUpstream(t, http.StatusOK)
	recoverFirst := &targetRecovery{provider: "sched-a"}
	f := newScheduledExecutionFixture(t, func(cfg *config.Config) {
		cfg.Providers["sched-a"] = config.ProviderConfig{APIFormat: "openai", APIKey: "fixture-operator-a", BaseURL: first.url, Models: []string{"backup-model"}}
		cfg.Providers["sched-b"] = config.ProviderConfig{APIFormat: "openai", APIKey: "fixture-operator-b", BaseURL: primary.url, Models: []string{"primary-upstream"}}
		cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
			"pool-model": {{Provider: "sched-a"}, {Provider: "sched-b", ModelOverride: "primary-upstream"}},
		}
		cfg.Routing.ModelFallbacks = map[string][]string{"pool-model": {"backup-model"}}
		cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2}
		cfg.Routing.Retry.Enabled = false
		cfg.Routing.AccessGroups = config.AccessGroupsConfig{
			"primary":  {Models: []string{"pool-model"}},
			"fallback": {Models: []string{"backup-model"}},
		}
	}, recoverFirst)
	router := f.srv.handlers.registry.Router()
	recoverFirst.router = router
	router.SetHealthy("sched-a", false)
	router.SetHealthy("sched-b", false)
	keys := f.srv.keyStore
	key := scheduledInternalKey(t, f, []string{"sched-a", "sched-b"})
	setScheduledTestMetadata(keys, key.ID, map[string]string{"access_groups": "primary,fallback"})
	id := submitScheduledModel(t, f, scheduledPeer, "pool-model")

	// sched-a recovers after resolution. With no override it receives the
	// resolved fallback's name; its 503 releases failover to the primary.
	select {
	case <-hold.started:
	case <-time.After(10 * time.Second):
		t.Fatal("the resolved fallback was never dispatched")
	}
	if got := first.sent(); !slices.Equal(got, []string{"backup-model"}) {
		t.Fatalf("first target got %v, want the resolution-time fallback backup-model", got)
	}
	setScheduledTestMetadata(keys, key.ID, map[string]string{"access_groups": "primary"})
	router.SetHealthy("sched-b", true)
	hold.free()
	f.wait(t)

	job, err := f.srv.handlers.scheduledStore.Get(id)
	if err != nil {
		t.Fatal(err)
	}
	if job.Status != scheduled.StatusCompleted || job.Attempts != 1 {
		t.Fatalf("job status %q, error %q, attempts %d; want completion on the first attempt", job.Status, job.Error, job.Attempts)
	}
	if got := primary.sent(); !slices.Equal(got, []string{"primary-upstream"}) {
		t.Fatalf("recovered primary got %v, want one call for primary-upstream", got)
	}
}

// A job whose requested model, or the provider that serves it, the key does
// not grant ends through the scheduler as not authorized on its first attempt,
// although attempts remain, and no provider is called: neither the primary nor
// the fallback, which the key does grant in the model case.
func TestScheduledJobWithAnUngrantedPrimaryIsTerminalWithNoUpstreamCall(t *testing.T) {
	for name, narrow := range map[string]func(keys *auth.KeyStore, id string){
		"model": func(keys *auth.KeyStore, id string) {
			keys.Update(id, nil, nil, []string{"other-model"}, nil, nil, "")
		},
		"provider": func(keys *auth.KeyStore, id string) {
			keys.Update(id, nil, nil, nil, []string{"backup"}, nil, "")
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

// With routing retry on, a retry of the same target goes back through no
// candidate or admission check: the only check between the first call's
// answer and the retried call is the one dispatchChat makes, reading the key
// as it is now. The first target's call starts, after its admission and the
// first dispatch check have passed with the key as it was, and the key is
// revoked while that call is in flight; the call then answers 503, the
// retryer backs off and retries the same target. Revoking during the call
// rather than during the backoff is the same window for the check, since
// nothing reads the key in between, and it needs no timing: the backoff's
// jitter can be zero. The retry is refused at dispatch, so the first target is
// called once only and the job is refused as not authorized. If dispatchChat
// did not read the key again (or read the bound snapshot), the retry would
// call the first target a second time; the second target's admission would
// then refuse the job, so the error alone would not tell, but the call count
// does. With the key unchanged the retry is sent: the first target is called
// twice and the second serves the job.
func TestScheduledRetryIsRefusedAtDispatchWhenTheKeyIsRevokedBeforeTheRetry(t *testing.T) {
	for _, revoke := range []bool{false, true} {
		t.Run(fmt.Sprintf("revoked=%t", revoke), func(t *testing.T) {
			hold := newScheduledHold()
			first := newScheduledHeldUpstream(t, hold)
			second := newScheduledTargetUpstream(t, http.StatusOK)
			f := newScheduledFailoverFixture(t,
				[]config.RoutingTargetConfig{{Provider: "sched-a"}, {Provider: "sched-b"}},
				map[string]*scheduledTargetUpstream{"sched-a": first, "sched-b": second},
				nil, func(cfg *config.Config) {
					// The OpenAI adapter reports the target's 503 as a 502 to the retryer.
					cfg.Routing.Retry = config.RetryConfig{Enabled: true, MaxRetries: 1, InitialDelay: time.Millisecond, Multiplier: 1, OnStatusCodes: []int{http.StatusBadGateway}}
				})
			var change func(keys *auth.KeyStore, id string)
			if revoke {
				change = func(keys *auth.KeyStore, id string) { keys.Revoke(id) }
			}
			err := runScheduledHeld(t, f, hold, change)
			if !revoke {
				if err != nil || first.calls.Load() != 2 || second.calls.Load() != 1 {
					t.Fatalf("unchanged key: %v, first target calls %d, second %d; want the retry sent (2 calls) and completion on the second target", err, first.calls.Load(), second.calls.Load())
				}
				return
			}
			if !errors.Is(err, scheduled.ErrNotAuthorized) {
				t.Fatalf("key revoked before the retry: %v, want not authorized", err)
			}
			if n := first.calls.Load(); n != 1 {
				t.Fatalf("the first target was called %d times; the retry after the revoke was sent", n)
			}
			if n := second.calls.Load(); n != 0 {
				t.Fatalf("the second target was called %d times after the key was revoked", n)
			}
		})
	}
}

// The same retry window as the test above, for the other ways the key can stop
// being the one the job was bound to while an attempt runs. The key carries an
// expiry an hour ahead from the start. The first target's call starts, after
// its admission and the first dispatch check have passed with the key as it
// was, and while that call is in flight the key is disabled, has its expiry
// moved into the past by a key sync (there is no clock to advance), is rotated
// to another hash under the same id, is moved to another organization, or is
// deleted. The call then answers 503 and the retry of the same target is
// refused at dispatch: the first target is called once only, the second not
// at all, and the job is refused as not authorized, which the scheduler does
// not retry. The auth plugin ran once, before the first call, and no plugin
// in this fixture re-admits the unchanged request, so on this path the key is
// read only by the check dispatchChat makes, and by the second target's
// admission, both through CurrentScheduledKey.
//
// Disabled: the status is set in place, as there is no setter for it, so the
// bound object changes too and no comparison with it can tell. Only the
// active-state check in CurrentScheduledKey refuses it; without that check
// the retry is sent and the second target serves the job. Unlike the
// revocation above, it also fails if that check accepted any status other than
// "revoked". Expired: a sync replaces the key with the same id, hash,
// organization and grants and an expiry in the past, so only the expiry half
// of the active-state check refuses it. Rotated, and moved to another
// organization: the key now under the bound id is active and grants the model
// and both targets, so only the identity comparison (id, hash, organization)
// refuses it; the organization is the owner here, as the key's Owner field is
// not part of its identity. Deleted: without the missing-key check the
// identity comparison reads a nil key, and the run panics after a provider
// call instead of being refused as not authorized. Moved to an access group
// without the model: the key stays active, keeps its identity and still grants
// gpt-4o and both targets, so only the dispatch check of its model access
// groups as they are now refuses it; the handler's group check had already
// passed with the key as it was bound.
//
// Re-syncing the key with its identity unchanged and its expiry still ahead
// lets the retry through and the second target serve the job, so neither
// replacing the key object nor the key having an expiry is what refuses the
// others.
func TestScheduledRetryIsRefusedAtDispatchWhenTheKeyChangesBeforeTheRetry(t *testing.T) {
	hash := auth.HashKey(scheduledCreator)
	resync := func(keys *auth.KeyStore, id, keyHash, org string, expires time.Time) {
		keys.SyncFromHashes([]auth.SyncedKey{{ID: id, KeyHash: keyHash, Metadata: map[string]string{"org_id": org}, Models: []string{"gpt-4o"}, ExpiresAt: &expires}})
	}
	resynced := func(keys *auth.KeyStore, id string) { resync(keys, id, hash, "alpha", time.Now().Add(2*time.Hour)) }
	disable := func(keys *auth.KeyStore, id string) { keys.Get(id).Status = "disabled" }
	expire := func(keys *auth.KeyStore, id string) { resync(keys, id, hash, "alpha", time.Now().Add(-time.Second)) }
	rotate := func(keys *auth.KeyStore, id string) {
		resync(keys, id, auth.HashKey("synthetic-replacement"), "alpha", time.Now().Add(time.Hour))
	}
	move := func(keys *auth.KeyStore, id string) { resync(keys, id, hash, "beta", time.Now().Add(time.Hour)) }
	remove := func(keys *auth.KeyStore, _ string) {
		resync(keys, "synthetic-other-id", auth.HashKey("synthetic-other"), "alpha", time.Now().Add(time.Hour))
	}
	regroup := func(keys *auth.KeyStore, id string) {
		setScheduledTestMetadata(keys, id, map[string]string{"access_groups": "mini-only"})
	}
	for _, tc := range []struct {
		name    string
		change  func(keys *auth.KeyStore, id string)
		changed func(k *auth.APIKey) bool
		refused bool
	}{
		{name: "re-synced unchanged", change: resynced, changed: func(k *auth.APIKey) bool {
			return k != nil && k.IsActive() && k.ExpiresAt != nil && k.ExpiresAt.After(time.Now().Add(time.Hour))
		}},
		{name: "disabled", change: disable, refused: true, changed: func(k *auth.APIKey) bool {
			return k != nil && k.Status == "disabled" && !k.IsExpired() && k.KeyHash == hash
		}},
		{name: "expired", change: expire, refused: true, changed: func(k *auth.APIKey) bool {
			return k != nil && k.Status == "active" && k.IsExpired() && k.KeyHash == hash && k.Metadata["org_id"] == "alpha"
		}},
		{name: "rotated", change: rotate, refused: true, changed: func(k *auth.APIKey) bool {
			return k != nil && k.IsActive() && k.KeyHash != hash && k.Metadata["org_id"] == "alpha" && k.CanAccessModel("gpt-4o")
		}},
		{name: "moved to another organization", change: move, refused: true, changed: func(k *auth.APIKey) bool {
			return k != nil && k.IsActive() && k.KeyHash == hash && k.Metadata["org_id"] == "beta" && k.CanAccessModel("gpt-4o")
		}},
		{name: "deleted", change: remove, refused: true, changed: func(k *auth.APIKey) bool { return k == nil }},
		{name: "moved to an access group without the model", change: regroup, refused: true, changed: func(k *auth.APIKey) bool {
			return k != nil && k.IsActive() && k.KeyHash == hash && k.Metadata["org_id"] == "alpha" && k.CanAccessModel("gpt-4o") &&
				k.CanAccessProvider("sched-a") && k.CanAccessProvider("sched-b") && k.Metadata["access_groups"] == "mini-only"
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			hold := newScheduledHold()
			first := newScheduledHeldUpstream(t, hold)
			second := newScheduledTargetUpstream(t, http.StatusOK)
			f := newScheduledFailoverFixture(t,
				[]config.RoutingTargetConfig{{Provider: "sched-a"}, {Provider: "sched-b"}},
				map[string]*scheduledTargetUpstream{"sched-a": first, "sched-b": second},
				nil, func(cfg *config.Config) {
					// The OpenAI adapter reports the target's 503 as a 502 to the retryer.
					cfg.Routing.Retry = config.RetryConfig{Enabled: true, MaxRetries: 1, InitialDelay: time.Millisecond, Multiplier: 1, OnStatusCodes: []int{http.StatusBadGateway}}
				})
			id := f.srv.keyStore.Lookup(scheduledCreator).ID
			resync(f.srv.keyStore, id, hash, "alpha", time.Now().Add(time.Hour))
			if k := f.srv.keyStore.Get(id); k == nil || !k.IsActive() || k.ExpiresAt == nil {
				t.Fatal("the key does not carry an expiry ahead before the run; the test would prove nothing")
			}
			err := runScheduledHeld(t, f, hold, tc.change)
			if !tc.changed(f.srv.keyStore.Get(id)) {
				t.Fatal("the key is not as the change should have left it; the test would prove nothing")
			}
			if !tc.refused {
				if err != nil || first.calls.Load() != 2 || second.calls.Load() != 1 {
					t.Fatalf("key re-synced unchanged: %v, first target calls %d, second %d; want the retry sent (2 calls) and completion on the second target", err, first.calls.Load(), second.calls.Load())
				}
				return
			}
			if !errors.Is(err, scheduled.ErrNotAuthorized) {
				t.Fatalf("key %s before the retry: %v, want not authorized", tc.name, err)
			}
			if n := first.calls.Load(); n != 1 {
				t.Fatalf("the first target was called %d times; the retry after the key was %s was sent", n, tc.name)
			}
			if n := second.calls.Load(); n != 0 {
				t.Fatalf("the second target was called %d times after the key was %s", n, tc.name)
			}
		})
	}
}

// scheduledInternalJob is a job submitted by the fixture's internal key,
// scheduledPeer, for model, with that key's providers narrowed to granted. The
// key's organization is given no providers of its own, so the job resolves
// through the gateway's routing, as a live request with that key would.
func scheduledInternalJob(t *testing.T, f *scheduledExecutionFixture, model string, granted []string) *scheduled.ScheduledJob {
	t.Helper()
	k := scheduledInternalKey(t, f, granted)
	return &scheduled.ScheduledJob{
		Principal: storedJobPrincipal(k.ID, k.Metadata["org_id"]),
		Submitter: k.ScheduledIdentity(),
		Request:   []byte(fmt.Sprintf(`{"model":%q,"messages":[{"role":"user","content":"test"}]}`, model)),
		ClientIP:  scheduledAddress,
	}
}

// scheduledInternalKey gives the fixture's internal key, scheduledPeer, the
// providers in granted, and its organization no providers of its own, and
// returns the key.
func scheduledInternalKey(t *testing.T, f *scheduledExecutionFixture, granted []string) *auth.APIKey {
	t.Helper()
	f.srv.handlers.tenantStore.Set("alpha", &tenant.OrgConfig{})
	k := f.srv.keyStore.Lookup(scheduledPeer)
	if k == nil || k.KeyType != "internal" {
		t.Fatal("the fixture's peer key is not an internal key; the test would prove nothing")
	}
	f.srv.keyStore.Update(k.ID, nil, nil, nil, granted, nil, "")
	return k
}

// newScheduledRoutingFixture routes gpt-4o to targets, picked by strategy,
// with provider failover off, so the routing pick alone decides which provider
// a job is sent to.
func newScheduledRoutingFixture(t *testing.T, strategy string, targets []config.RoutingTargetConfig, upstreams map[string]*scheduledTargetUpstream, configure ...func(*config.Config)) *scheduledExecutionFixture {
	t.Helper()
	return newScheduledExecutionFixture(t, func(cfg *config.Config) {
		for id, u := range upstreams {
			cfg.Providers[id] = config.ProviderConfig{APIFormat: "openai", APIKey: "fixture-operator-" + id, BaseURL: u.url, Models: []string{"gpt-4o"}}
		}
		cfg.Routing.DefaultStrategy = strategy
		cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"gpt-4o": targets}
		cfg.Routing.Failover = config.FailoverConfig{}
		for _, c := range configure {
			c(cfg)
		}
	})
}

// An internal key's scheduled job is routed only among the targets the key
// grants. The route has one ungranted target, listed first or last (and, under
// weighted, far heavier), and two granted ones, so the strategy still picks
// between two targets once the ungranted one is left out. Under round-robin
// and weighted routing every job goes to a granted target and the ungranted
// one is never called. Three jobs run on each fixture: round-robin alternates,
// so if the ungranted target were not left out of the pick, one of three
// consecutive picks would land on it whichever place it is listed in, and
// under weighted almost every pick would; that job would be refused as not
// authorized. Under round-robin both granted targets serve a job, so the pick
// among them is still the strategy's. A live request with an internal key
// applies no provider list at all, so this is a rule for scheduled jobs only.
func TestScheduledInternalKeyRoutingPicksOnlyAGrantedTarget(t *testing.T) {
	for _, strategy := range []string{"round-robin", "weighted"} {
		for _, ungrantedFirst := range []bool{true, false} {
			t.Run(fmt.Sprintf("%s/ungranted-first=%t", strategy, ungrantedFirst), func(t *testing.T) {
				ungranted := newScheduledTargetUpstream(t, http.StatusOK)
				g := newScheduledTargetUpstream(t, http.StatusOK)
				h := newScheduledTargetUpstream(t, http.StatusOK)
				u := config.RoutingTargetConfig{Provider: "sched-u", Weight: 1000000}
				targets := []config.RoutingTargetConfig{u, {Provider: "sched-g", Weight: 1}, {Provider: "sched-h", Weight: 1}}
				if !ungrantedFirst {
					targets = []config.RoutingTargetConfig{targets[1], targets[2], u}
				}
				f := newScheduledRoutingFixture(t, strategy, targets,
					map[string]*scheduledTargetUpstream{"sched-u": ungranted, "sched-g": g, "sched-h": h})
				for i := 0; i < 3; i++ {
					out, err := f.srv.executeScheduled(scheduledInternalJob(t, f, "gpt-4o", []string{"sched-g", "sched-h"}))
					if err != nil {
						t.Fatalf("job %d with granted targets: %v", i+1, err)
					}
					if !strings.Contains(string(out), "target answer") {
						t.Fatalf("job %d: the result is not a granted target's answer", i+1)
					}
				}
				if n := ungranted.calls.Load(); n != 0 {
					t.Fatalf("the ungranted target was called %d times", n)
				}
				if a, b := g.calls.Load(), h.calls.Load(); a+b != 3 || (strategy == "round-robin" && (a == 0 || b == 0)) {
					t.Fatalf("granted targets were called %d and %d times; want 3 in all, and under round-robin each at least once", a, b)
				}
				if n := f.calls.Load(); n != 0 {
					t.Fatalf("a provider outside the route was called %d times", n)
				}
			})
		}
	}
}

// When the key grants none of the model's routing targets (here its only
// target), the job is refused as not authorized and no provider is called, not
// even sched-g, which the key grants but which is not a target of the route.
// The target is healthy, so an unrestricted resolution (nothing excluded)
// picks it whichever provider the model map names for gpt-4o (every provider
// here lists it), and the handler's provider check refuses that pick with 403.
// The job is not moved to the model map's provider when that is sched-g.
func TestScheduledInternalKeyWithNoGrantedTargetIsRefused(t *testing.T) {
	u := newScheduledTargetUpstream(t, http.StatusOK)
	g := newScheduledTargetUpstream(t, http.StatusOK)
	f := newScheduledRoutingFixture(t, "round-robin",
		[]config.RoutingTargetConfig{{Provider: "sched-u"}},
		map[string]*scheduledTargetUpstream{"sched-u": u, "sched-g": g})
	_, err := f.srv.executeScheduled(scheduledInternalJob(t, f, "gpt-4o", []string{"sched-g"}))
	if !errors.Is(err, scheduled.ErrNotAuthorized) {
		t.Fatalf("job with no granted target: %v, want not authorized", err)
	}
	if a, b, o := u.calls.Load(), g.calls.Load(), f.calls.Load(); a != 0 || b != 0 || o != 0 {
		t.Fatalf("upstream calls: %d, %d, %d; want none", a, b, o)
	}
}

// A route whose targets the key does not grant is refused only where an
// unrestricted resolution (nothing excluded) would have gone to one of them.
// pool-model's only target, sched-u, is unhealthy, and no model-map entry names
// a provider for pool-model, so the unrestricted resolution finds no provider
// for it and goes on to its model fallback, model-g, served by sched-g. The
// scheduled job does the same whether or not the key grants sched-u: when the
// key grants sched-g, model-g serves it with one call. When the key grants
// neither, the fallback is skipped and the job fails with the primary's own
// unavailability, which stays retryable: the excluded, unhealthy target does
// not refuse the job. sched-u is never sent anything.
func TestScheduledInternalKeyWithNoPickableTargetAndNoLookupTriesModelFallbacks(t *testing.T) {
	for _, tc := range []struct {
		name    string
		granted []string
		served  bool
	}{
		{name: "target not granted, fallback granted", granted: []string{"sched-g"}, served: true},
		{name: "target and fallback granted", granted: []string{"sched-g", "sched-u"}, served: true},
		{name: "neither granted", granted: []string{"openai"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			u := newScheduledTargetUpstream(t, http.StatusOK)
			g := newScheduledTargetUpstream(t, http.StatusOK)
			f := newScheduledExecutionFixture(t, func(cfg *config.Config) {
				cfg.Providers["sched-u"] = config.ProviderConfig{APIFormat: "openai", APIKey: "fixture-operator-sched-u", BaseURL: u.url, Models: []string{"sched-u-model"}}
				cfg.Providers["sched-g"] = config.ProviderConfig{APIFormat: "openai", APIKey: "fixture-operator-sched-g", BaseURL: g.url, Models: []string{"model-g"}}
				cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"pool-model": {{Provider: "sched-u"}}}
				cfg.Routing.ModelFallbacks = map[string][]string{"pool-model": {"model-g"}}
			})
			f.srv.handlers.registry.Router().SetHealthy("sched-u", false)
			_, err := f.srv.executeScheduled(scheduledInternalJob(t, f, "pool-model", tc.granted))
			if u.calls.Load() != 0 || f.calls.Load() != 0 {
				t.Fatalf("upstream calls: unhealthy target %d, other %d; want none", u.calls.Load(), f.calls.Load())
			}
			if tc.served {
				if got := g.sent(); err != nil || len(got) != 1 || got[0] != "model-g" {
					t.Fatalf("%v, fallback provider got %v; want completion with one call for model-g", err, got)
				}
				return
			}
			if err == nil || errors.Is(err, scheduled.ErrNotAuthorized) || errors.Is(err, scheduled.ErrRefusedByPolicy) || errors.Is(err, scheduled.ErrOutcomeUnknown) {
				t.Fatalf("%v, want the primary's retryable error", err)
			}
			// The primary's unavailability is a 503, which the scheduler retries.
			if want := "scheduled completion failed with status 503"; err.Error() != want {
				t.Fatalf("%v, want %q", err, want)
			}
			if n := g.calls.Load(); n != 0 {
				t.Fatalf("the ungranted fallback provider was called %d times", n)
			}
		})
	}
}

// An internal key's job whose primary does not resolve falls back at
// resolution time (resolveProviderForOrg). The primary, pool-model, is served
// only by a routing target on sched-p, which is unhealthy; model-a is served
// only by sched-a, which the key does not grant, and model-b only by sched-b,
// which it does. With the chain [model-a, model-b] model-a is skipped and the
// job completes on model-b; with [model-a] alone the job fails with the
// primary's own unavailability, which stays retryable, and nothing is sent.
func TestScheduledInternalKeyResolveFallbackSkipsAnUngrantedCandidate(t *testing.T) {
	for _, tc := range []struct {
		name  string
		chain []string
	}{
		{name: "ungranted then granted", chain: []string{"model-a", "model-b"}},
		{name: "ungranted only", chain: []string{"model-a"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			pool := newScheduledTargetUpstream(t, http.StatusOK)
			a := newScheduledTargetUpstream(t, http.StatusOK)
			b := newScheduledTargetUpstream(t, http.StatusOK)
			f := newScheduledExecutionFixture(t, func(cfg *config.Config) {
				cfg.Providers["sched-p"] = config.ProviderConfig{APIFormat: "openai", APIKey: "fixture-operator-sched-p", BaseURL: pool.url, Models: []string{"sched-p-model"}}
				cfg.Providers["sched-a"] = config.ProviderConfig{APIFormat: "openai", APIKey: "fixture-operator-sched-a", BaseURL: a.url, Models: []string{"model-a"}}
				cfg.Providers["sched-b"] = config.ProviderConfig{APIFormat: "openai", APIKey: "fixture-operator-sched-b", BaseURL: b.url, Models: []string{"model-b"}}
				cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"pool-model": {{Provider: "sched-p"}}}
				cfg.Routing.ModelFallbacks = map[string][]string{"pool-model": tc.chain}
			})
			f.srv.handlers.registry.Router().SetHealthy("sched-p", false)
			_, err := f.srv.executeScheduled(scheduledInternalJob(t, f, "pool-model", []string{"sched-p", "sched-b"}))
			if pool.calls.Load() != 0 || a.calls.Load() != 0 || f.calls.Load() != 0 {
				t.Fatalf("upstream calls: pool %d, ungranted fallback %d, other %d; want none", pool.calls.Load(), a.calls.Load(), f.calls.Load())
			}
			if len(tc.chain) > 1 {
				if got := b.sent(); err != nil || len(got) != 1 || got[0] != "model-b" {
					t.Fatalf("chain %v: %v, granted fallback got %v; want completion with one call for model-b", tc.chain, err, got)
				}
				return
			}
			if err == nil || errors.Is(err, scheduled.ErrNotAuthorized) || errors.Is(err, scheduled.ErrRefusedByPolicy) || errors.Is(err, scheduled.ErrOutcomeUnknown) {
				t.Fatalf("chain %v: %v, want the primary's retryable error", tc.chain, err)
			}
			if n := b.calls.Load(); n != 0 {
				t.Fatalf("a provider outside the chain was called %d times", n)
			}
		})
	}
}

// The same resolution-time fallback, where the only fallback model has two
// routing targets: sched-a, which the key does not grant and which the routing
// pick with nothing excluded takes, and sched-b, which it does grant. The
// primary, pool-model, does not resolve (its only target, sched-p, is
// unhealthy). sched-a is excluded and model-b resolved again, so sched-b serves
// the job with one call for model-b, and the fallback model is not abandoned
// after its first pick.
func TestScheduledInternalKeyResolveFallbackTriesTheModelsOtherProvider(t *testing.T) {
	pool := newScheduledTargetUpstream(t, http.StatusOK)
	a := newScheduledTargetUpstream(t, http.StatusOK)
	b := newScheduledTargetUpstream(t, http.StatusOK)
	f := newScheduledExecutionFixture(t, func(cfg *config.Config) {
		cfg.Providers["sched-p"] = config.ProviderConfig{APIFormat: "openai", APIKey: "fixture-operator-sched-p", BaseURL: pool.url, Models: []string{"sched-p-model"}}
		cfg.Providers["sched-a"] = config.ProviderConfig{APIFormat: "openai", APIKey: "fixture-operator-sched-a", BaseURL: a.url, Models: []string{"model-b"}}
		cfg.Providers["sched-b"] = config.ProviderConfig{APIFormat: "openai", APIKey: "fixture-operator-sched-b", BaseURL: b.url, Models: []string{"model-b"}}
		cfg.Routing.DefaultStrategy = "least-latency"
		cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
			"pool-model": {{Provider: "sched-p"}},
			"model-b":    {{Provider: "sched-a"}, {Provider: "sched-b"}},
		}
		cfg.Routing.ModelFallbacks = map[string][]string{"pool-model": {"model-b"}}
	})
	router := f.srv.handlers.registry.Router()
	// Least latency takes sched-a first. The seeds are far apart, so samples
	// recorded while the job runs cannot reorder them.
	router.RecordLatency("sched-a", time.Hour)
	router.RecordLatency("sched-b", 1000*time.Hour)
	router.SetHealthy("sched-p", false)
	if pick, err := f.srv.handlers.registry.ResolveForScope("model-b", nil, nil); err != nil || pick.Provider.ID() != "sched-a" {
		t.Fatal("the pick for model-b with nothing excluded is not sched-a; the test would prove nothing")
	}
	out, err := f.srv.executeScheduled(scheduledInternalJob(t, f, "pool-model", []string{"sched-p", "sched-b"}))
	if err != nil || !strings.Contains(string(out), "target answer") {
		t.Fatalf("%v; want sched-b's answer for model-b", err)
	}
	if got := b.sent(); len(got) != 1 || got[0] != "model-b" {
		t.Fatalf("sched-b got %v; want one call for model-b", got)
	}
	if p, x, o := pool.calls.Load(), a.calls.Load(), f.calls.Load(); p != 0 || x != 0 || o != 0 {
		t.Fatalf("upstream calls: pool %d, ungranted sched-a %d, other %d; want none", p, x, o)
	}
}

// gpt-4o is in the model map, so its routing keeps to targets that send it
// under its own name: sched-u does, sched-g overrides it to gpt-4o-prod and is
// never offered. The model map names sched-u, so the lookup that follows a
// failed pick is fixed too (every provider here lists gpt-4o), and it is the
// ungranted sched-u whether or not the pick could land on it. An internal
// key that grants sched-g but not sched-u is refused as not authorized on the
// job's first attempt, though attempts remain, and nothing is sent: an
// unrestricted resolution (nothing excluded) picks the healthy sched-u, which
// the handler's provider check refuses with 403, and the job is not moved to
// the granted sched-g, where that resolution does not go. With sched-u granted
// instead, sched-u serves the job under the model's own name, as that
// resolution does, so the refusal is the exclusion's and not the fixture's.
func TestScheduledExactModelRouteWithItsExactTargetUngrantedIsTerminal(t *testing.T) {
	for _, tc := range []struct {
		name    string
		granted []string
		refused bool
	}{
		{name: "only the overriding target granted", granted: []string{"sched-g"}, refused: true},
		{name: "the exact target granted", granted: []string{"sched-u"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			u := newScheduledTargetUpstream(t, http.StatusOK)
			g := newScheduledTargetUpstream(t, http.StatusOK)
			f := newScheduledRoutingFixture(t, "round-robin",
				[]config.RoutingTargetConfig{{Provider: "sched-u"}, {Provider: "sched-g", ModelOverride: "gpt-4o-prod"}},
				map[string]*scheduledTargetUpstream{"sched-u": u, "sched-g": g},
				func(cfg *config.Config) { cfg.ModelMap = map[string]string{"gpt-4o": "sched-u"} })
			scheduledInternalKey(t, f, tc.granted)
			id := f.submit(t, scheduledPeer, time.Second)
			f.wait(t)
			job, err := f.srv.handlers.scheduledStore.Get(id)
			if err != nil {
				t.Fatal(err)
			}
			if job.MaxAttempts < 2 {
				t.Fatalf("max attempts %d leaves no room for a retry; the test would prove nothing", job.MaxAttempts)
			}
			if !tc.refused {
				if got := u.sent(); job.Status != scheduled.StatusCompleted || job.Attempts != 1 || len(got) != 1 || got[0] != "gpt-4o" {
					t.Fatalf("exact target granted: status %q, error %q, attempts %d, sched-u got %v; want completion on attempt 1 with one call for gpt-4o", job.Status, job.Error, job.Attempts, got)
				}
				if n := g.calls.Load(); n != 0 {
					t.Fatalf("the overriding target was called %d times", n)
				}
				return
			}
			if job.Status != scheduled.StatusFailed || job.Error != scheduled.ErrNotAuthorized.Error() || job.Attempts != 1 || job.Response != nil {
				t.Fatalf("exact target not granted: status %q, error %q, attempts %d; want failed, not authorized, 1 attempt", job.Status, job.Error, job.Attempts)
			}
			if a, b, o := u.calls.Load(), g.calls.Load(), f.calls.Load(); a != 0 || b != 0 || o != 0 {
				t.Fatalf("upstream calls: sched-u %d, sched-g %d, other %d; want none", a, b, o)
			}
		})
	}
}

// gpt-4o is in the model map, which names sched-g. Its routing keeps to
// sched-u, the one target that sends gpt-4o under its own name, and never
// offers sched-g, which overrides it to gpt-4o-prod. The internal key grants
// sched-g, not sched-u.
//
// While sched-u is healthy, an unrestricted resolution (nothing excluded) picks
// sched-u, and the handler's provider check refuses it with 403. The job is
// refused as not authorized on its first attempt and nothing is sent: it is
// not moved to sched-g, though resolution with sched-u excluded reaches sched-g
// through the model map, because the unrestricted resolution does not go there.
//
// With sched-u unhealthy, the pick finds nothing whatever the key grants and
// the unrestricted resolution goes to the model map's provider, sched-g, which
// is sent gpt-4o under its own name. The job completes there on its first
// attempt, as that resolution does. When the key grants sched-h instead,
// sched-g is excluded too: the unrestricted resolution would go to the
// ungranted sched-g and be refused with 403, and so is the job, with nothing
// sent.
func TestScheduledExactModelRouteFallsToAGrantedModelMapProviderOnlyWhenThePickCannot(t *testing.T) {
	for _, tc := range []struct {
		name     string
		uHealthy bool
		granted  []string
		served   bool
	}{
		{name: "exact target healthy", uHealthy: true, granted: []string{"sched-g"}},
		{name: "exact target unhealthy", granted: []string{"sched-g"}, served: true},
		{name: "exact target unhealthy and the model map provider not granted", granted: []string{"sched-h"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			u := newScheduledTargetUpstream(t, http.StatusOK)
			g := newScheduledTargetUpstream(t, http.StatusOK)
			h := newScheduledTargetUpstream(t, http.StatusOK)
			f := newScheduledRoutingFixture(t, "round-robin",
				[]config.RoutingTargetConfig{{Provider: "sched-u"}, {Provider: "sched-g", ModelOverride: "gpt-4o-prod"}},
				map[string]*scheduledTargetUpstream{"sched-u": u, "sched-g": g, "sched-h": h},
				func(cfg *config.Config) { cfg.ModelMap = map[string]string{"gpt-4o": "sched-g"} })
			f.srv.handlers.registry.Router().SetHealthy("sched-u", tc.uHealthy)
			scheduledInternalKey(t, f, tc.granted)
			id := f.submit(t, scheduledPeer, time.Second)
			f.wait(t)
			job, err := f.srv.handlers.scheduledStore.Get(id)
			if err != nil {
				t.Fatal(err)
			}
			if job.MaxAttempts < 2 {
				t.Fatalf("max attempts %d leaves no room for a retry; the test would prove nothing", job.MaxAttempts)
			}
			if a, b, o := u.calls.Load(), h.calls.Load(), f.calls.Load(); a != 0 || b != 0 || o != 0 {
				t.Fatalf("upstream calls: sched-u %d, sched-h %d, other %d; want none", a, b, o)
			}
			if tc.served {
				if got := g.sent(); job.Status != scheduled.StatusCompleted || job.Attempts != 1 || len(got) != 1 || got[0] != "gpt-4o" {
					t.Fatalf("status %q, error %q, attempts %d, sched-g got %v; want completion on attempt 1 with one call for gpt-4o", job.Status, job.Error, job.Attempts, got)
				}
				return
			}
			if job.Status != scheduled.StatusFailed || job.Error != scheduled.ErrNotAuthorized.Error() || job.Attempts != 1 || job.Response != nil {
				t.Fatalf("status %q, error %q, attempts %d; want failed, not authorized, 1 attempt", job.Status, job.Error, job.Attempts)
			}
			if n := g.calls.Load(); n != 0 {
				t.Fatalf("sched-g was called %d times", n)
			}
		})
	}
}

// gpt-4o routes to sched-u1 and sched-u2, both sending it under its own name,
// and the model map names sched-u1. The internal key grants sched-u2 only, and
// sched-u2 is unhealthy, so resolution with sched-u1 excluded finds no target
// and its model-map lookup is the excluded sched-u1: it fails either way.
//
// With sched-u1 healthy, an unrestricted resolution (nothing excluded) picks
// sched-u1, which the handler's provider check refuses with 403. With sched-u1
// unhealthy too, its pick finds nothing and it goes to the model map's
// provider, sched-u1, refused the same way. In both the job is refused as not
// authorized on its first attempt, though attempts remain, and nothing is
// sent: the failed resolution is not treated as an unavailable route to be
// retried. With sched-u2 healthy (the control), the pick is made among the
// granted targets and sched-u2 serves the job.
func TestScheduledRouteWhoseUnrestrictedResolutionIsUngrantedIsTerminal(t *testing.T) {
	for _, tc := range []struct {
		name      string
		u1Healthy bool
		u2Healthy bool
		served    bool
	}{
		{name: "pickable ungranted target", u1Healthy: true},
		{name: "no pickable target and an ungranted model map provider"},
		{name: "control: a granted target is pickable", u1Healthy: true, u2Healthy: true, served: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			u1 := newScheduledTargetUpstream(t, http.StatusOK)
			u2 := newScheduledTargetUpstream(t, http.StatusOK)
			f := newScheduledRoutingFixture(t, "round-robin",
				[]config.RoutingTargetConfig{{Provider: "sched-u1"}, {Provider: "sched-u2"}},
				map[string]*scheduledTargetUpstream{"sched-u1": u1, "sched-u2": u2},
				func(cfg *config.Config) { cfg.ModelMap = map[string]string{"gpt-4o": "sched-u1"} })
			f.srv.handlers.registry.Router().SetHealthy("sched-u1", tc.u1Healthy)
			f.srv.handlers.registry.Router().SetHealthy("sched-u2", tc.u2Healthy)
			scheduledInternalKey(t, f, []string{"sched-u2"})
			id := f.submit(t, scheduledPeer, time.Second)
			f.wait(t)
			job, err := f.srv.handlers.scheduledStore.Get(id)
			if err != nil {
				t.Fatal(err)
			}
			if job.MaxAttempts < 2 {
				t.Fatalf("max attempts %d leaves no room for a retry; the test would prove nothing", job.MaxAttempts)
			}
			if a, o := u1.calls.Load(), f.calls.Load(); a != 0 || o != 0 {
				t.Fatalf("upstream calls: sched-u1 %d, other %d; want none", a, o)
			}
			if tc.served {
				if got := u2.sent(); job.Status != scheduled.StatusCompleted || job.Attempts != 1 || len(got) != 1 || got[0] != "gpt-4o" {
					t.Fatalf("status %q, error %q, attempts %d, sched-u2 got %v; want completion on attempt 1 with one call for gpt-4o", job.Status, job.Error, job.Attempts, got)
				}
				return
			}
			if job.Status != scheduled.StatusFailed || job.Error != scheduled.ErrNotAuthorized.Error() || job.Attempts != 1 || job.Response != nil {
				t.Fatalf("status %q, error %q, attempts %d; want failed, not authorized, 1 attempt", job.Status, job.Error, job.Attempts)
			}
			if n := u2.calls.Load(); n != 0 {
				t.Fatalf("sched-u2 was called %d times", n)
			}
		})
	}
}

// scheduledResolution binds the internal key, scheduledPeer, whose providers
// are granted, as a replay does at the start of an attempt; then applies
// change to the key, and only then resolves gpt-4o as the chat handler does
// for that key. Chat resolves before the request plugins run, so nothing else
// reads the key in between. It returns the bound context, the request context
// (rc.Provider is the resolved provider) and the resolution's error.
func scheduledResolution(t *testing.T, f *scheduledExecutionFixture, granted []string, change func(keys *auth.KeyStore, id string)) (context.Context, *models.RequestContext, error) {
	t.Helper()
	scheduledInternalKey(t, f, granted)
	k := f.srv.keyStore.Lookup(scheduledPeer)
	ctx, ok := f.srv.keyStore.BindScheduledKey(context.Background(), k.ScheduledIdentity())
	if !ok {
		t.Fatal("bind failed")
	}
	if change != nil {
		change(f.srv.keyStore, k.ID)
	}
	rc := &models.RequestContext{Model: "gpt-4o", Metadata: map[string]string{"key_type": "internal", "org_id": "alpha"}}
	p, _, err := f.srv.handlers.resolveProviderForOrg(ctx, rc, "gpt-4o", nil)
	if (p == nil) == (err == nil) {
		t.Fatalf("resolution returned provider %v and error %v", p, err)
	}
	return ctx, rc, err
}

// The exclusion made before the routing pick reads the key as it is at
// resolution, not as it was bound. The key is bound granting sched-u only;
// before resolution its grant moves to sched-g only. The weighted pick, which
// would land on sched-u almost every time, goes to sched-g, and the bound copy
// still grants sched-u alone, so the copy is not what was read. With the key
// unchanged the pick goes to sched-u.
func TestScheduledRoutingExclusionUsesTheKeyAsItIsAtResolution(t *testing.T) {
	for _, changed := range []bool{false, true} {
		t.Run(fmt.Sprintf("changed=%t", changed), func(t *testing.T) {
			f := newScheduledRoutingFixture(t, "weighted",
				[]config.RoutingTargetConfig{{Provider: "sched-u", Weight: 1000000}, {Provider: "sched-g", Weight: 1}},
				map[string]*scheduledTargetUpstream{"sched-u": newScheduledTargetUpstream(t, http.StatusOK), "sched-g": newScheduledTargetUpstream(t, http.StatusOK)})
			var change func(keys *auth.KeyStore, id string)
			want := "sched-u"
			if changed {
				change = func(keys *auth.KeyStore, id string) { keys.Update(id, nil, nil, nil, []string{"sched-g"}, nil, "") }
				want = "sched-g"
			}
			ctx, rc, err := scheduledResolution(t, f, []string{"sched-u"}, change)
			if bound := auth.ScheduledKey(ctx); bound == nil || !bound.CanAccessProvider("sched-u") || bound.CanAccessProvider("sched-g") {
				t.Fatal("the bound copy does not grant sched-u alone; the test would prove nothing")
			}
			if err != nil || rc.Provider != want {
				t.Fatalf("resolution: provider %q, error %v; want %s", rc.Provider, err, want)
			}
		})
	}
}

// A key that is gone by resolution ends the exclusion walk at once: the
// refusal is not an exclusion of one target, no set is returned, and
// resolution fails with it before any pick. The job is then refused as not
// authorized, which the scheduler does not retry, and no provider is resolved,
// so nothing is sent. The key granted both targets when it was bound.
func TestScheduledRoutingExclusionStopsWhenTheKeyIsGoneAtResolution(t *testing.T) {
	f := newScheduledRoutingFixture(t, "round-robin",
		[]config.RoutingTargetConfig{{Provider: "sched-u"}, {Provider: "sched-g"}},
		map[string]*scheduledTargetUpstream{"sched-u": newScheduledTargetUpstream(t, http.StatusOK), "sched-g": newScheduledTargetUpstream(t, http.StatusOK)})
	revoke := func(keys *auth.KeyStore, id string) {
		if !keys.Revoke(id) {
			t.Fatal("the key was not revoked; the test would prove nothing")
		}
	}
	ctx, _, err := scheduledResolution(t, f, []string{"sched-u", "sched-g"}, revoke)
	if routing.DispatchRejection(err) == nil {
		t.Fatalf("resolution with the key revoked: %v, want the key's refusal", err)
	}
	excluded, walkErr := scheduledExcludedTargets(ctx, f.srv.handlers.registry, "gpt-4o")
	if excluded != nil || routing.DispatchRejection(walkErr) == nil {
		t.Fatalf("exclusion walk with the key revoked: set %v, error %v; want no set and the key's refusal", excluded, walkErr)
	}
	w := httptest.NewRecorder()
	models.WriteErrorFromError(w, err)
	if got := scheduledRefusal(w); w.Code != http.StatusForbidden || got != scheduled.ErrNotAuthorized {
		t.Fatalf("the refusal is written as %d and classified as %v; want 403, not authorized", w.Code, got)
	}
}

// submitScheduledModel submits, as key, a job for model due a second from now,
// as submit does for gpt-4o, and returns its id.
func submitScheduledModel(t *testing.T, f *scheduledExecutionFixture, key, model string) string {
	t.Helper()
	body := fmt.Sprintf(`{"scheduled_at":%q,"webhook_url":"https://example.invalid/done","request":{"model":%q,"stream":true,"messages":[{"role":"user","content":"test"}]}}`, time.Now().Add(time.Second).Format(time.RFC3339Nano), model)
	w := f.request(http.MethodPost, "/v1/scheduled", key, body)
	if w.Code != http.StatusCreated {
		t.Fatalf("submit returned %d", w.Code)
	}
	var j scheduled.ScheduledJob
	if err := json.Unmarshal(w.Body.Bytes(), &j); err != nil || j.ID == "" {
		t.Fatal("missing scheduled job id")
	}
	return j.ID
}

// pool-model has no model-map entry: no provider lists it (every provider here
// lists only gpt-4o) and the model map does not name it. Its only routing
// target, sched-u, sends it under its own name and is healthy. An internal key
// that grants sched-g, a registered provider that is not a target, and not
// sched-u is refused as not authorized on the job's first attempt, though
// attempts remain, and nothing is sent: an unrestricted resolution (nothing
// excluded) picks sched-u, which the handler's provider check refuses with
// 403, and the job is not moved anywhere else. With sched-u granted instead
// (the control), sched-u serves the job under pool-model on its first attempt,
// so the refusal is the exclusion's and not the fixture's.
func TestScheduledUnmappedModelRouteWithItsOnlyTargetUngrantedIsTerminal(t *testing.T) {
	for _, tc := range []struct {
		name    string
		granted []string
		served  bool
	}{
		{name: "only a provider that is not a target granted", granted: []string{"sched-g"}},
		{name: "control: the target granted", granted: []string{"sched-u"}, served: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			u := newScheduledTargetUpstream(t, http.StatusOK)
			g := newScheduledTargetUpstream(t, http.StatusOK)
			f := newScheduledRoutingFixture(t, "round-robin", nil,
				map[string]*scheduledTargetUpstream{"sched-u": u, "sched-g": g},
				func(cfg *config.Config) {
					cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"pool-model": {{Provider: "sched-u"}}}
				})
			picks, lookup := f.srv.handlers.registry.UnrestrictedResolution("pool-model", nil)
			if !slices.Equal(picks, []string{"sched-u"}) || lookup != "" {
				t.Fatalf("unrestricted resolution: picks %v, lookup %q; want sched-u alone and no model-map provider, or the test would prove nothing", picks, lookup)
			}
			scheduledInternalKey(t, f, tc.granted)
			id := submitScheduledModel(t, f, scheduledPeer, "pool-model")
			f.wait(t)
			job, err := f.srv.handlers.scheduledStore.Get(id)
			if err != nil {
				t.Fatal(err)
			}
			if job.MaxAttempts < 2 {
				t.Fatalf("max attempts %d leaves no room for a retry; the test would prove nothing", job.MaxAttempts)
			}
			if b, o := g.calls.Load(), f.calls.Load(); b != 0 || o != 0 {
				t.Fatalf("upstream calls: sched-g %d, other %d; want none", b, o)
			}
			if tc.served {
				if got := u.sent(); job.Status != scheduled.StatusCompleted || job.Attempts != 1 || len(got) != 1 || got[0] != "pool-model" {
					t.Fatalf("target granted: status %q, error %q, attempts %d, sched-u got %v; want completion on attempt 1 with one call for pool-model", job.Status, job.Error, job.Attempts, got)
				}
				return
			}
			if job.Status != scheduled.StatusFailed || job.Error != scheduled.ErrNotAuthorized.Error() || job.Attempts != 1 || job.Response != nil {
				t.Fatalf("target not granted: status %q, error %q, attempts %d; want failed, not authorized, 1 attempt", job.Status, job.Error, job.Attempts)
			}
			if n := u.calls.Load(); n != 0 {
				t.Fatalf("the ungranted target was called %d times", n)
			}
		})
	}
}

// scheduledResolutionRefused refuses only where the unrestricted resolution
// would go to an excluded provider. "model" routes to u and v, which both send
// it under its own name; h is a registered provider that is not a target.
// Every provider lists only its own model, so "model" has a model-map entry
// only when mapped names one. While some target is pickable the picks alone
// decide, whatever the lookup; once both targets are unhealthy there are no
// picks and the model map's provider decides; with no entry either, nothing is
// refused. An empty or missing excluded set, or an empty unrestricted
// resolution, refuses nothing.
func TestScheduledResolutionRefusedOnlyWhereTheUnrestrictedResolutionIsExcluded(t *testing.T) {
	for _, tc := range []struct {
		name       string
		mapped     string
		healthy    bool
		excluded   map[string]bool
		wantPicks  []string
		wantLookup string
		want       bool
	}{
		{name: "every pick excluded, lookup granted", mapped: "h", healthy: true, excluded: map[string]bool{"u": true, "v": true}, wantPicks: []string{"u", "v"}, wantLookup: "h", want: true},
		{name: "a pick not excluded, lookup excluded", mapped: "u", healthy: true, excluded: map[string]bool{"u": true}, wantPicks: []string{"u", "v"}, wantLookup: "u"},
		{name: "no picks, lookup excluded", mapped: "u", excluded: map[string]bool{"u": true, "v": true}, wantLookup: "u", want: true},
		{name: "no picks, lookup granted", mapped: "h", excluded: map[string]bool{"u": true, "v": true}, wantLookup: "h"},
		{name: "no picks, no lookup", excluded: map[string]bool{"u": true, "v": true}},
		{name: "nil excluded set, picks", healthy: true, wantPicks: []string{"u", "v"}},
		{name: "empty excluded set, no picks, lookup a target", mapped: "u", excluded: map[string]bool{}, wantLookup: "u"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg := &config.Config{
				Providers: map[string]config.ProviderConfig{
					"u": {APIFormat: "openai", BaseURL: "https://u.example", Models: []string{"u-only"}},
					"v": {APIFormat: "openai", BaseURL: "https://v.example", Models: []string{"v-only"}},
					"h": {APIFormat: "openai", BaseURL: "https://h.example", Models: []string{"h-only"}},
				},
				Routing: config.RoutingConfig{
					DefaultStrategy: "round-robin",
					Targets:         map[string][]config.RoutingTargetConfig{"model": {{Provider: "u"}, {Provider: "v"}}},
				},
			}
			if tc.mapped != "" {
				cfg.ModelMap = map[string]string{"model": tc.mapped}
			}
			r, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { r.Close() })
			r.Router().SetHealthy("u", tc.healthy)
			r.Router().SetHealthy("v", tc.healthy)
			picks, lookup := r.UnrestrictedResolution("model", nil)
			if !slices.Equal(picks, tc.wantPicks) || lookup != tc.wantLookup {
				t.Fatalf("unrestricted resolution: picks %v, lookup %q; want %v, %q, or the test would prove nothing", picks, lookup, tc.wantPicks, tc.wantLookup)
			}
			if got := scheduledResolutionRefused(providers.Unrestricted{Picks: picks, Lookup: lookup}, tc.excluded); got != tc.want {
				t.Fatalf("refused = %t, want %t", got, tc.want)
			}
			// The combined read reports the same unrestricted resolution
			// whenever something is excluded.
			if len(tc.excluded) > 0 {
				_, u, _ := r.ResolveForScopeWithUnrestricted("model", tc.excluded, nil)
				if !slices.Equal(u.Picks, tc.wantPicks) || u.Lookup != tc.wantLookup {
					t.Fatalf("combined read: picks %v, lookup %q; want %v, %q", u.Picks, u.Lookup, tc.wantPicks, tc.wantLookup)
				}
			}
		})
	}
	if scheduledResolutionRefused(providers.Unrestricted{}, map[string]bool{"u": true}) {
		t.Fatal("refused with no unrestricted resolution")
	}
}

// The restricted resolution and the unrestricted one it is compared with are
// judged from one read of the targets and their health. "model" routes to u
// and g, both sending it under its own name, and has no model-map entry; the
// key's exclusions leave out u. A target's health is flipped in the router
// while the resolution runs, from the independent-credential check, which is
// asked about an unhealthy target after the targets were read (it answers
// that no target is independently served). In both directions the verdict is
// the one the targets had when they were read, and a fresh read afterwards
// would have given the other verdict, so the flip did land in between.
//
//   - u healthy, g unhealthy, g readmitted during the resolution: the
//     restricted pick finds no target, and the unrestricted pick could land
//     only on the excluded u, so the job is refused. Reading health again
//     would have seen g pickable and let the job go on as unavailable.
//   - u and g unhealthy, u readmitted during the resolution: neither
//     resolution finds a target and there is no model-map provider, so the
//     job is not refused and goes on as unavailable. Reading health again
//     would have seen only the excluded u pickable and refused it.
func TestScheduledResolutionVerdictUsesOneReadOfTargetHealth(t *testing.T) {
	for _, tc := range []struct {
		name     string
		uHealthy bool
		readmit  string
		want     bool
	}{
		{name: "granted target readmitted in between", uHealthy: true, readmit: "g", want: true},
		{name: "excluded target readmitted in between", readmit: "u"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg := &config.Config{
				Providers: map[string]config.ProviderConfig{
					"u": {APIFormat: "openai", BaseURL: "https://u.example", Models: []string{"u-only"}},
					"g": {APIFormat: "openai", BaseURL: "https://g.example", Models: []string{"g-only"}},
				},
				Routing: config.RoutingConfig{
					DefaultStrategy: "round-robin",
					Targets:         map[string][]config.RoutingTargetConfig{"model": {{Provider: "u"}, {Provider: "g"}}},
				},
			}
			r, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { r.Close() })
			r.Router().SetHealthy("u", tc.uHealthy)
			r.Router().SetHealthy("g", false)
			excluded := map[string]bool{"u": true}
			flipped := false
			independent := func(string) bool {
				if !flipped {
					flipped = true
					r.Router().SetHealthy(tc.readmit, true)
				}
				return false
			}
			result, u, err := r.ResolveForScopeWithUnrestricted("model", excluded, independent)
			if !flipped {
				t.Fatal("the health flip never ran during the resolution; the test would prove nothing")
			}
			if err == nil {
				t.Fatalf("restricted resolution served %q; want no target found", result.Provider.ID())
			}
			if got := scheduledResolutionRefused(u, excluded); got != tc.want {
				t.Fatalf("refused = %t (picks %v, lookup %q), want %t", got, u.Picks, u.Lookup, tc.want)
			}
			picks, lookup := r.UnrestrictedResolution("model", nil)
			if scheduledResolutionRefused(providers.Unrestricted{Picks: picks, Lookup: lookup}, excluded) == tc.want {
				t.Fatalf("a fresh read gives the same verdict (picks %v); the flip did not change it and the test would prove nothing", picks)
			}
		})
	}
}

// scheduledHookPlugin runs a test callback at priority 90 inside the request
// pipeline, after provider resolution and before dispatch or failover.
type scheduledHookPlugin struct {
	name string
	fn   func()
}

func (p *scheduledHookPlugin) Name() string { return p.name }
func (*scheduledHookPlugin) Priority() int  { return 90 }
func (p *scheduledHookPlugin) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	if p.fn != nil {
		p.fn()
	}
	return pipeline.ResultContinue()
}
func (*scheduledHookPlugin) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

// When a scheduled job loses both its requested-model grant and its fallback
// grant while the primary call is in flight, model fallback selection stops
// with not authorized on the first attempt instead of skipping the fallback and
// letting the primary's retryable error requeue the job.
func TestScheduledFallbackLosingBothModelGrantsIsTerminal(t *testing.T) {
	for _, tc := range []struct {
		name   string
		change func(keys *auth.KeyStore, id string)
	}{
		{
			name: "access groups lose requested and fallback models",
			change: func(keys *auth.KeyStore, id string) {
				setScheduledTestMetadata(keys, id, map[string]string{"access_groups": "mini-only"})
			},
		},
		{
			name: "model list loses requested and fallback models",
			change: func(keys *auth.KeyStore, id string) {
				keys.Update(id, nil, nil, []string{"mini-only"}, nil, nil)
			},
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			hold := newScheduledHold()
			defer hold.free()
			fx := newHeldScheduledFallbackFixture(t, []string{"other-model"}, []string{"gpt-4o", "other-model"}, hold)
			keys := fx.srv.keyStore
			keyID := keys.Lookup(scheduledCreator).ID
			setScheduledTestMetadata(keys, keyID, map[string]string{"access_groups": "wide"})

			id := fx.submit(t, scheduledCreator, time.Second)
			select {
			case <-hold.started:
			case <-time.After(10 * time.Second):
				t.Fatal("the primary was never called")
			}
			tc.change(keys, keyID)
			hold.free()
			fx.wait(t)

			job, err := fx.srv.handlers.scheduledStore.Get(id)
			if err != nil {
				t.Fatal(err)
			}
			if job.MaxAttempts < 2 {
				t.Fatal("the scheduler must have a retry available")
			}
			if job.Status != scheduled.StatusFailed || job.Error != scheduled.ErrNotAuthorized.Error() || job.Attempts != 1 {
				t.Fatalf("job after losing both grants: status %q, error %q, attempts %d; want failed, not authorized, 1 attempt", job.Status, job.Error, job.Attempts)
			}
			if p, fb := fx.primaryCalls.Load(), fx.fallbackCalls.Load(); p != 1 || fb != 0 {
				t.Fatalf("upstream calls: primary %d, fallback %d; want 1 and 0", p, fb)
			}
		})
	}
}

// When resolution selected a fallback model and the key later loses only that
// fallback's grant, a failover target with no model override (which would
// inherit the denied fallback) is skipped without blocking a later healthy
// target whose override serves the still-granted requested model.
func TestScheduledFailoverSkipsDeniedFallbackTargetForLaterPrimaryOverride(t *testing.T) {
	hold := newScheduledHold()
	defer hold.free()
	first := newScheduledHeldUpstream(t, hold)
	middle := newScheduledTargetUpstream(t, http.StatusOK)
	primary := newScheduledTargetUpstream(t, http.StatusOK)
	recoverFirst := &targetRecovery{provider: "sched-a"}
	f := newScheduledExecutionFixture(t, func(cfg *config.Config) {
		cfg.Providers["sched-a"] = config.ProviderConfig{APIFormat: "openai", APIKey: "fixture-operator-a", BaseURL: first.url, Models: []string{"backup-model"}}
		cfg.Providers["sched-b"] = config.ProviderConfig{APIFormat: "openai", APIKey: "fixture-operator-b", BaseURL: middle.url, Models: []string{"sched-b-only"}}
		cfg.Providers["sched-c"] = config.ProviderConfig{APIFormat: "openai", APIKey: "fixture-operator-c", BaseURL: primary.url, Models: []string{"primary-upstream"}}
		cfg.Routing.DefaultStrategy = "least-latency"
		cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
			"pool-model": {
				{Provider: "sched-a"},
				{Provider: "sched-b"},
				{Provider: "sched-c", ModelOverride: "primary-upstream"},
			},
		}
		cfg.Routing.ModelFallbacks = map[string][]string{"pool-model": {"backup-model"}}
		cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2}
		cfg.Routing.Retry.Enabled = false
		cfg.Routing.AccessGroups = config.AccessGroupsConfig{
			"primary":  {Models: []string{"pool-model"}},
			"fallback": {Models: []string{"backup-model"}},
		}
	}, recoverFirst)
	router := f.srv.handlers.registry.Router()
	recoverFirst.router = router
	router.RecordLatency("sched-a", time.Hour)
	router.RecordLatency("sched-b", 1000*time.Hour)
	router.RecordLatency("sched-c", 1000000*time.Hour)
	router.SetHealthy("sched-a", false)
	router.SetHealthy("sched-b", false)
	router.SetHealthy("sched-c", false)

	keys := f.srv.keyStore
	key := scheduledInternalKey(t, f, []string{"sched-a", "sched-b", "sched-c"})
	setScheduledTestMetadata(keys, key.ID, map[string]string{"access_groups": "primary,fallback"})
	id := submitScheduledModel(t, f, scheduledPeer, "pool-model")

	select {
	case <-hold.started:
	case <-time.After(10 * time.Second):
		t.Fatal("the resolved fallback was never dispatched")
	}
	if got := first.sent(); !slices.Equal(got, []string{"backup-model"}) {
		t.Fatalf("first target got %v, want backup-model", got)
	}
	setScheduledTestMetadata(keys, key.ID, map[string]string{"access_groups": "primary"})
	router.SetHealthy("sched-b", true)
	router.SetHealthy("sched-c", true)
	hold.free()
	f.wait(t)

	job, err := f.srv.handlers.scheduledStore.Get(id)
	if err != nil {
		t.Fatal(err)
	}
	if job.Status != scheduled.StatusCompleted || job.Attempts != 1 {
		t.Fatalf("job status %q, error %q, attempts %d; want completion on the first attempt", job.Status, job.Error, job.Attempts)
	}
	if n := middle.calls.Load(); n != 0 {
		t.Fatalf("middle target without override was called %d times, want 0", n)
	}
	if got := primary.sent(); !slices.Equal(got, []string{"primary-upstream"}) {
		t.Fatalf("primary override target got %v, want one call for primary-upstream", got)
	}
}

// A failover attempt on a primary-override target clears FallbackAccessGroupModel
// for that attempt. Moving on to a target with no override must restore the
// bound fallback group model so a retry of that second target refuses dispatch
// if the fallback group is revoked while its first call is in flight.
func TestScheduledFailoverRestoresFallbackGroupBeforeTargetRetry(t *testing.T) {
	for _, removeFallback := range []bool{false, true} {
		t.Run(fmt.Sprintf("removeFallback=%t", removeFallback), func(t *testing.T) {
			hold := newScheduledHold()
			defer hold.free()
			first := newScheduledTargetUpstream(t, http.StatusServiceUnavailable)
			second := &scheduledTargetUpstream{}
			secondSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method == http.MethodGet {
					fmt.Fprint(w, `{"data":[]}`)
					return
				}
				second.recordCall(r)
				if second.calls.Load() == 1 {
					hold.wait(r)
					w.WriteHeader(http.StatusServiceUnavailable)
					return
				}
				w.Header().Set("Content-Type", "application/json")
				fmt.Fprint(w, `{"model":"backup-model","choices":[{"message":{"role":"assistant","content":"retry ok"}}]}`)
			}))
			t.Cleanup(secondSrv.Close)
			t.Cleanup(hold.free)
			second.url = secondSrv.URL
			var router *routing.Router
			recoverBoth := &scheduledHookPlugin{
				name: "recover-both",
				fn: func() {
					router.SetHealthy("sched-a", true)
					router.SetHealthy("sched-b", true)
				},
			}
			f := newScheduledExecutionFixture(t, func(cfg *config.Config) {
				cfg.Providers["sched-a"] = config.ProviderConfig{APIFormat: "openai", APIKey: "fixture-operator-a", BaseURL: first.url, Models: []string{"primary-upstream"}}
				cfg.Providers["sched-b"] = config.ProviderConfig{APIFormat: "openai", APIKey: "fixture-operator-b", BaseURL: second.url, Models: []string{"backup-model"}}
				cfg.Routing.DefaultStrategy = "least-latency"
				cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
					"pool-model": {
						{Provider: "sched-a", ModelOverride: "primary-upstream"},
						{Provider: "sched-b"},
					},
				}
				cfg.Routing.ModelFallbacks = map[string][]string{"pool-model": {"backup-model"}}
				cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2}
				cfg.Routing.Retry = config.RetryConfig{Enabled: true, MaxRetries: 1, InitialDelay: time.Millisecond, Multiplier: 1, OnStatusCodes: []int{http.StatusBadGateway}}
				cfg.Routing.AccessGroups = config.AccessGroupsConfig{
					"primary":  {Models: []string{"pool-model"}},
					"fallback": {Models: []string{"backup-model"}},
				}
			}, recoverBoth)
			router = f.srv.handlers.registry.Router()
			router.RecordLatency("sched-a", time.Hour)
			router.RecordLatency("sched-b", 1000*time.Hour)
			router.SetHealthy("sched-a", false)
			router.SetHealthy("sched-b", false)

			keys := f.srv.keyStore
			key := scheduledInternalKey(t, f, []string{"sched-a", "sched-b"})
			setScheduledTestMetadata(keys, key.ID, map[string]string{"access_groups": "primary,fallback"})
			job := &scheduled.ScheduledJob{
				Principal: storedJobPrincipal(key.ID, key.Metadata["org_id"]),
				Submitter: key.ScheduledIdentity(),
				Request:   []byte(`{"model":"pool-model","messages":[{"role":"user","content":"test"}]}`),
				ClientIP:  scheduledAddress,
			}

			done := make(chan error, 1)
			go func() {
				_, err := f.srv.executeScheduled(job)
				done <- err
			}()
			select {
			case <-hold.started:
			case err := <-done:
				t.Fatalf("run ended before second target call started: %v", err)
			case <-time.After(10 * time.Second):
				t.Fatal("second target was never called")
			}
			if got := first.sent(); len(got) == 0 || got[0] != "primary-upstream" {
				t.Fatalf("first target got %v, want primary-upstream before failover to second target", got)
			}
			if got := second.sent(); !slices.Equal(got, []string{"backup-model"}) {
				t.Fatalf("second target initial call got %v, want backup-model", got)
			}
			if removeFallback {
				setScheduledTestMetadata(keys, key.ID, map[string]string{"access_groups": "primary"})
			}
			hold.free()
			err := <-done

			if !removeFallback {
				if err != nil {
					t.Fatalf("unchanged key: %v, want retry completion on second target", err)
				}
				if n := second.calls.Load(); n != 2 {
					t.Fatalf("unchanged key: second target calls %d, want 2 (initial + retry)", n)
				}
				return
			}
			if !errors.Is(err, scheduled.ErrNotAuthorized) {
				t.Fatalf("fallback group removed before retry: %v, want not authorized", err)
			}
			if n := second.calls.Load(); n != 1 {
				t.Fatalf("second target was called %d times after fallback group removal, want 1", n)
			}
		})
	}
}

// Resolution-time model fallbacks skip candidates denied by the key's current
// access groups, even when the key's model list allows them, and select the
// next granted candidate.
func TestScheduledResolveFallbackSkipsGroupDeniedCandidate(t *testing.T) {
	for _, tc := range []struct {
		name   string
		chain  []string
		served bool
	}{
		{name: "group-denied then group-granted", chain: []string{"model-a", "model-b"}, served: true},
		{name: "group-denied only", chain: []string{"model-a"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			pool := newScheduledTargetUpstream(t, http.StatusOK)
			a := newScheduledTargetUpstream(t, http.StatusOK)
			b := newScheduledTargetUpstream(t, http.StatusOK)
			f := newScheduledExecutionFixture(t, func(cfg *config.Config) {
				cfg.Providers["sched-p"] = config.ProviderConfig{APIFormat: "openai", APIKey: "fixture-operator-p", BaseURL: pool.url, Models: []string{"sched-p-only"}}
				cfg.Providers["sched-a"] = config.ProviderConfig{APIFormat: "openai", APIKey: "fixture-operator-a", BaseURL: a.url, Models: []string{"model-a"}}
				cfg.Providers["sched-b"] = config.ProviderConfig{APIFormat: "openai", APIKey: "fixture-operator-b", BaseURL: b.url, Models: []string{"model-b"}}
				cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"pool-model": {{Provider: "sched-p"}}}
				cfg.Routing.ModelFallbacks = map[string][]string{"pool-model": tc.chain}
				cfg.Routing.AccessGroups = config.AccessGroupsConfig{
					"primary":    {Models: []string{"pool-model"}},
					"fallback-a": {Models: []string{"model-a"}},
					"fallback-b": {Models: []string{"model-b"}},
				}
			})
			f.srv.handlers.registry.Router().SetHealthy("sched-p", false)
			key := scheduledInternalKey(t, f, []string{"sched-p", "sched-a", "sched-b"})
			setScheduledTestMetadata(f.srv.keyStore, key.ID, map[string]string{"access_groups": "primary,fallback-b"})

			// Verify resolution itself skips the group-denied candidate before
			// pre-plugins ever run (isolation of resolveProviderForOrg's check).
			boundCtx, ok := f.srv.keyStore.BindScheduledKey(context.Background(), key.ScheduledIdentity())
			if !ok {
				t.Fatal("bind failed")
			}
			resolveRC := &models.RequestContext{
				Model:    "pool-model",
				Request:  &models.ChatCompletionRequest{Model: "pool-model"},
				Metadata: map[string]string{"key_type": "internal", "org_id": "alpha"},
			}
			_, resolvedModel, resolveErr := f.srv.handlers.resolveProviderForOrg(boundCtx, resolveRC, "pool-model", nil)
			if tc.served {
				if resolveErr != nil || resolveRC.Provider != "sched-b" || resolvedModel != "model-b" {
					t.Fatalf("resolveProviderForOrg(%v): provider %q, model %q, err %v; want sched-b / model-b", tc.chain, resolveRC.Provider, resolvedModel, resolveErr)
				}
			} else if resolveErr == nil {
				t.Fatalf("resolveProviderForOrg(%v) selected %q/%q; want error when only candidate is group-denied", tc.chain, resolveRC.Provider, resolvedModel)
			}

			job := &scheduled.ScheduledJob{
				Principal: storedJobPrincipal(key.ID, key.Metadata["org_id"]),
				Submitter: key.ScheduledIdentity(),
				Request:   []byte(`{"model":"pool-model","messages":[{"role":"user","content":"test"}]}`),
				ClientIP:  scheduledAddress,
			}
			_, err := f.srv.executeScheduled(job)
			if pool.calls.Load() != 0 || a.calls.Load() != 0 {
				t.Fatalf("upstream calls: pool %d, denied fallback %d; want none", pool.calls.Load(), a.calls.Load())
			}
			if tc.served {
				if got := b.sent(); err != nil || !slices.Equal(got, []string{"model-b"}) {
					t.Fatalf("chain %v: err %v, model-b calls %v; want completion with one call for model-b", tc.chain, err, got)
				}
				return
			}
			if err == nil || errors.Is(err, scheduled.ErrNotAuthorized) || errors.Is(err, scheduled.ErrRefusedByPolicy) || errors.Is(err, scheduled.ErrOutcomeUnknown) {
				t.Fatalf("chain %v: err %v, want primary retryable unavailability", tc.chain, err)
			}
			if n := b.calls.Load(); n != 0 {
				t.Fatalf("unrelated fallback provider was called %d times", n)
			}
		})
	}
}

// When resolution selects a model fallback and records FallbackAccessGroupModel,
// losing only that fallback's access group after selection and before dispatch
// refuses the job as not authorized on its first attempt with zero upstream calls.
func TestScheduledResolveFallbackRefusedAtDispatchAfterGroupLoss(t *testing.T) {
	for _, removeFallback := range []bool{false, true} {
		t.Run(fmt.Sprintf("removeFallback=%t", removeFallback), func(t *testing.T) {
			pool := newScheduledTargetUpstream(t, http.StatusOK)
			fb := newScheduledTargetUpstream(t, http.StatusOK)
			var keys *auth.KeyStore
			var keyID string
			narrowAfterResolve := &scheduledHookPlugin{
				name: "narrow-after-resolve",
				fn: func() {
					if removeFallback {
						setScheduledTestMetadata(keys, keyID, map[string]string{"access_groups": "primary"})
					}
				},
			}
			f := newScheduledExecutionFixture(t, func(cfg *config.Config) {
				cfg.Providers["sched-p"] = config.ProviderConfig{APIFormat: "openai", APIKey: "fixture-operator-p", BaseURL: pool.url, Models: []string{"sched-p-only"}}
				cfg.Providers["sched-fb"] = config.ProviderConfig{APIFormat: "openai", APIKey: "fixture-operator-fb", BaseURL: fb.url, Models: []string{"backup-model"}}
				cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"pool-model": {{Provider: "sched-p"}}}
				cfg.Routing.ModelFallbacks = map[string][]string{"pool-model": {"backup-model"}}
				cfg.Routing.Failover = config.FailoverConfig{Enabled: false}
				cfg.Routing.AccessGroups = config.AccessGroupsConfig{
					"primary":  {Models: []string{"pool-model"}},
					"fallback": {Models: []string{"backup-model"}},
				}
			}, narrowAfterResolve)
			f.srv.handlers.registry.Router().SetHealthy("sched-p", false)
			keys = f.srv.keyStore
			key := scheduledInternalKey(t, f, []string{"sched-p", "sched-fb"})
			keyID = key.ID
			setScheduledTestMetadata(keys, keyID, map[string]string{"access_groups": "primary,fallback"})

			id := submitScheduledModel(t, f, scheduledPeer, "pool-model")
			f.wait(t)
			job, err := f.srv.handlers.scheduledStore.Get(id)
			if err != nil {
				t.Fatal(err)
			}
			if job.MaxAttempts < 2 {
				t.Fatal("the scheduler must have a retry available")
			}
			if n := pool.calls.Load(); n != 0 {
				t.Fatalf("unhealthy primary was called %d times", n)
			}
			if !removeFallback {
				if got := fb.sent(); job.Status != scheduled.StatusCompleted || job.Attempts != 1 || !slices.Equal(got, []string{"backup-model"}) {
					t.Fatalf("control: status %q, error %q, attempts %d, fb got %v; want completion with one call for backup-model", job.Status, job.Error, job.Attempts, got)
				}
				return
			}
			if job.Status != scheduled.StatusFailed || job.Error != scheduled.ErrNotAuthorized.Error() || job.Attempts != 1 {
				t.Fatalf("after fallback group loss: status %q, error %q, attempts %d; want failed, not authorized, 1 attempt", job.Status, job.Error, job.Attempts)
			}
			if n := fb.calls.Load(); n != 0 {
				t.Fatalf("fallback upstream was called %d times after group loss, want 0", n)
			}
		})
	}
}

// openStream rechecks the current scheduled key and access groups (including
// FallbackAccessGroupModel) before opening an upstream stream, and marks
// dispatch once admitted so a stream dispatch enforces the same boundary as
// non-streaming chat dispatch.
func TestScheduledStreamOpenRechecksKeyAndGroupsBeforeDispatch(t *testing.T) {
	for _, tc := range []struct {
		name          string
		fallbackGroup string
		mutate        func(keys *auth.KeyStore, id string)
		refused       bool
	}{
		{name: "unchanged"},
		{
			name:    "key revoked before openStream",
			mutate:  func(keys *auth.KeyStore, id string) { keys.Revoke(id) },
			refused: true,
		},
		{
			name: "requested model group lost before openStream",
			mutate: func(keys *auth.KeyStore, id string) {
				setScheduledTestMetadata(keys, id, map[string]string{"access_groups": "mini-only"})
			},
			refused: true,
		},
		{
			name:          "bound fallback group lost before openStream",
			fallbackGroup: "backup-model",
			mutate: func(keys *auth.KeyStore, id string) {
				setScheduledTestMetadata(keys, id, map[string]string{"access_groups": "primary"})
			},
			refused: true,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var upstreamCalls atomic.Int32
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method == http.MethodGet {
					fmt.Fprint(w, `{"data":[]}`)
					return
				}
				upstreamCalls.Add(1)
				w.Header().Set("Content-Type", "text/event-stream")
				fmt.Fprint(w, "data: {\"id\":\"sched-stream\",\"object\":\"chat.completion.chunk\",\"model\":\"gpt-4o\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"ok\"},\"finish_reason\":null}]}\n\n")
				fmt.Fprint(w, "data: [DONE]\n\n")
			}))
			t.Cleanup(upstream.Close)

			var keys *auth.KeyStore
			var keyID string
			mutateBeforeStream := &scheduledHookPlugin{
				name: "mutate-before-stream",
				fn: func() {
					if tc.mutate != nil {
						tc.mutate(keys, keyID)
					}
				},
			}
			f := newScheduledExecutionFixture(t, func(cfg *config.Config) {
				p := cfg.Providers["openai"]
				p.BaseURL = upstream.URL
				cfg.Providers["openai"] = p
				cfg.Routing.Failover = config.FailoverConfig{Enabled: false}
				cfg.Routing.AccessGroups = config.AccessGroupsConfig{
					"primary":  {Models: []string{"gpt-4o"}},
					"fallback": {Models: []string{"backup-model"}},
				}
			}, mutateBeforeStream)

			keys = f.srv.keyStore
			k := keys.Lookup(scheduledCreator)
			keyID = k.ID
			keys.Update(keyID, nil, nil, []string{"gpt-4o", "backup-model"}, []string{"openai"}, nil)
			setScheduledTestMetadata(keys, keyID, map[string]string{"access_groups": "primary,fallback"})
			boundCtx, ok := keys.BindScheduledKey(context.Background(), keys.Get(keyID).ScheduledIdentity())
			if !ok {
				t.Fatal("bind failed")
			}
			dispatched := new(atomic.Bool)
			boundCtx = context.WithValue(boundCtx, scheduledDispatchKey{}, dispatched)

			provider, ok := f.srv.handlers.registry.GetProvider("openai")
			if !ok {
				t.Fatal("missing openai provider")
			}
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.RequestID = "req-sched-stream"
			rc.Model = "gpt-4o"
			rc.Provider = "openai"
			rc.RequestHeaders = http.Header{}
			rc.Request = &models.ChatCompletionRequest{
				Model:    "gpt-4o",
				Stream:   true,
				Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"test"`)}},
			}
			rc.Metadata["client_ip"] = scheduledAddress
			rc.Metadata["org_id"] = "alpha"
			rc.Metadata["key_access_groups"] = "primary,fallback"
			if tc.fallbackGroup != "" {
				rc.Request.Model = tc.fallbackGroup
				rc.Flags.FallbackAccessGroupModel = tc.fallbackGroup
			}

			w := httptest.NewRecorder()
			f.srv.handlers.handleStream(boundCtx, w, rc, provider, nil)

			if !tc.refused {
				if w.Code != http.StatusOK {
					t.Fatalf("unchanged stream: status %d (%s), want 200", w.Code, w.Body.String())
				}
				if upstreamCalls.Load() != 1 {
					t.Fatalf("unchanged stream: upstream calls %d, want 1", upstreamCalls.Load())
				}
				if !dispatched.Load() {
					t.Fatal("unchanged stream: markScheduledDispatch was not recorded")
				}
				return
			}
			if w.Code != http.StatusForbidden || scheduledRefusal(w) != scheduled.ErrNotAuthorized {
				t.Fatalf("%s: status %d, refusal %v; want 403 not authorized", tc.name, w.Code, scheduledRefusal(w))
			}
			if n := upstreamCalls.Load(); n != 0 {
				t.Fatalf("%s: upstream stream was called %d times, want 0", tc.name, n)
			}
			if dispatched.Load() {
				t.Fatalf("%s: markScheduledDispatch was set despite dispatch refusal", tc.name)
			}
		})
	}
}
