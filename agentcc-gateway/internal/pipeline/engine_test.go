package pipeline

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/url"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// mockPlugin is a test plugin.
type mockPlugin struct {
	name     string
	priority int
	onReq    func(ctx context.Context, rc *models.RequestContext) PluginResult
	onResp   func(ctx context.Context, rc *models.RequestContext) PluginResult
}

func (m *mockPlugin) Name() string  { return m.name }
func (m *mockPlugin) Priority() int { return m.priority }
func (m *mockPlugin) ProcessRequest(ctx context.Context, rc *models.RequestContext) PluginResult {
	if m.onReq != nil {
		return m.onReq(ctx, rc)
	}
	return ResultContinue()
}
func (m *mockPlugin) ProcessResponse(ctx context.Context, rc *models.RequestContext) PluginResult {
	if m.onResp != nil {
		return m.onResp(ctx, rc)
	}
	return ResultContinue()
}

// mockObserver is a mockPlugin that only reads the request.
type mockObserver struct{ *mockPlugin }

func (mockObserver) IsPostParallel() bool { return true }

func TestEnginePassThrough(t *testing.T) {
	providerCalled := false
	plugin := &mockPlugin{name: "noop", priority: 1}

	engine := NewEngine(plugin)

	rc := models.AcquireRequestContext()
	defer rc.Release()

	err := engine.Process(context.Background(), rc, func(ctx context.Context, rc *models.RequestContext) error {
		providerCalled = true
		rc.Response = &models.ChatCompletionResponse{ID: "test"}
		return nil
	})

	if err != nil {
		t.Fatalf("Process error: %v", err)
	}
	if !providerCalled {
		t.Error("provider should have been called")
	}
	if rc.Response == nil || rc.Response.ID != "test" {
		t.Error("response should be set")
	}
}

func TestEngineShortCircuit(t *testing.T) {
	providerCalled := false

	cachedResp := &models.ChatCompletionResponse{ID: "cached"}
	cachePlugin := &mockPlugin{
		name:     "cache",
		priority: 1,
		onReq: func(ctx context.Context, rc *models.RequestContext) PluginResult {
			return ResultShortCircuit(cachedResp)
		},
	}

	postPluginRan := false
	tracePlugin := &mockPlugin{
		name:     "trace",
		priority: 2,
		onResp: func(ctx context.Context, rc *models.RequestContext) PluginResult {
			postPluginRan = true
			return ResultContinue()
		},
	}

	engine := NewEngine(cachePlugin, tracePlugin)

	rc := models.AcquireRequestContext()
	defer rc.Release()

	err := engine.Process(context.Background(), rc, func(ctx context.Context, rc *models.RequestContext) error {
		providerCalled = true
		return nil
	})

	if err != nil {
		t.Fatalf("Process error: %v", err)
	}
	if providerCalled {
		t.Error("provider should NOT have been called (short-circuited)")
	}
	if rc.Response != cachedResp {
		t.Error("response should be the cached response")
	}
	if !rc.Flags.ShortCircuited {
		t.Error("ShortCircuited flag should be set")
	}
	if !postPluginRan {
		t.Error("post-plugins should still run after short-circuit")
	}
}

func TestEngineErrorShortCircuit(t *testing.T) {
	providerCalled := false

	authPlugin := &mockPlugin{
		name:     "auth",
		priority: 1,
		onReq: func(ctx context.Context, rc *models.RequestContext) PluginResult {
			return ResultError(models.ErrUnauthorized("bad key"))
		},
	}

	engine := NewEngine(authPlugin)

	rc := models.AcquireRequestContext()
	defer rc.Release()

	err := engine.Process(context.Background(), rc, func(ctx context.Context, rc *models.RequestContext) error {
		providerCalled = true
		return nil
	})

	if err == nil {
		t.Fatal("Process should return error")
	}
	if providerCalled {
		t.Error("provider should NOT have been called")
	}

	apiErr, ok := err.(*models.APIError)
	if !ok {
		t.Fatalf("error should be *APIError, got %T", err)
	}
	if apiErr.Status != 401 {
		t.Errorf("status = %d, want 401", apiErr.Status)
	}
}

func TestEngineProviderError(t *testing.T) {
	postPluginRan := false

	tracePlugin := &mockPlugin{
		name:     "trace",
		priority: 1,
		onResp: func(ctx context.Context, rc *models.RequestContext) PluginResult {
			postPluginRan = true
			return ResultContinue()
		},
	}

	engine := NewEngine(tracePlugin)

	rc := models.AcquireRequestContext()
	defer rc.Release()

	err := engine.Process(context.Background(), rc, func(ctx context.Context, rc *models.RequestContext) error {
		return models.ErrUpstreamProvider(500, "provider broke")
	})

	if err == nil {
		t.Fatal("Process should return error")
	}
	if !postPluginRan {
		t.Error("post-plugins should run even when provider errors")
	}
}

func TestEngineDecisionFailureLogOmitsVendorText(t *testing.T) {
	var logs bytes.Buffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logs, nil)))
	defer slog.SetDefault(prev)

	engine := NewEngine()
	for _, endpoint := range []string{"decision", "chat"} {
		logs.Reset()
		rc := models.AcquireRequestContext()
		rc.EndpointType = endpoint
		engine.Process(context.Background(), rc, func(ctx context.Context, rc *models.RequestContext) error {
			return models.ErrUpstreamProvider(422, "question q1 quotes PRIVATE-STATE")
		})
		rc.Release()

		leaked := strings.Contains(logs.String(), "PRIVATE-STATE")
		if endpoint == "decision" && leaked {
			t.Errorf("decision failure log carries vendor text: %s", logs.String())
		}
		if endpoint == "chat" && !leaked {
			t.Errorf("chat failure log lost its error detail: %s", logs.String())
		}
		if !strings.Contains(logs.String(), "provider call failed") {
			t.Errorf("%s: no failure log line: %s", endpoint, logs.String())
		}
	}
}

func TestEnginePluginOrdering(t *testing.T) {
	var order []string

	makePlugin := func(name string, prio int) Plugin {
		return &mockPlugin{
			name:     name,
			priority: prio,
			onReq: func(ctx context.Context, rc *models.RequestContext) PluginResult {
				order = append(order, "pre_"+name)
				return ResultContinue()
			},
			onResp: func(ctx context.Context, rc *models.RequestContext) PluginResult {
				order = append(order, "post_"+name)
				return ResultContinue()
			},
		}
	}

	// Register in reverse order to verify sorting.
	engine := NewEngine(makePlugin("c", 30), makePlugin("a", 10), makePlugin("b", 20))

	rc := models.AcquireRequestContext()
	defer rc.Release()

	engine.Process(context.Background(), rc, func(ctx context.Context, rc *models.RequestContext) error {
		order = append(order, "provider")
		return nil
	})

	expected := []string{"pre_a", "pre_b", "pre_c", "provider", "post_a", "post_b", "post_c"}
	if len(order) != len(expected) {
		t.Fatalf("order length = %d, want %d: %v", len(order), len(expected), order)
	}
	for i, v := range expected {
		if order[i] != v {
			t.Errorf("order[%d] = %q, want %q", i, order[i], v)
		}
	}
}

func TestEngineContextCancelled(t *testing.T) {
	engine := NewEngine()

	rc := models.AcquireRequestContext()
	defer rc.Release()

	ctx, cancel := context.WithCancel(context.Background())
	cancel() // Cancel before processing.

	err := engine.Process(ctx, rc, func(ctx context.Context, rc *models.RequestContext) error {
		t.Error("provider should not be called when context is cancelled")
		return nil
	})

	if err == nil {
		t.Fatal("Process should return error for cancelled context")
	}
	if !rc.Flags.Timeout {
		t.Error("Timeout flag should be set")
	}
}

// A request out of time is a timeout, not whatever refusal a later plugin
// makes of a context that has ended. Who the caller is still comes first.
func TestEngineOutOfTimeIsATimeoutAfterAuth(t *testing.T) {
	expired, cancel := context.WithDeadline(context.Background(), time.Now().Add(-time.Second))
	defer cancel()
	for _, keyValid := range []bool{true, false} {
		auth := &mockPlugin{name: "auth", priority: 20, onReq: func(context.Context, *models.RequestContext) PluginResult {
			if !keyValid {
				return ResultError(models.ErrUnauthorized("invalid key"))
			}
			return ResultContinue()
		}}
		policy := &mockPlugin{name: "toolpolicy", priority: 36, onReq: func(context.Context, *models.RequestContext) PluginResult {
			return ResultError(models.ErrBadRequest("policy", "cannot read the body"))
		}}
		observed := false
		trace := mockObserver{&mockPlugin{name: "otel", priority: 34, onReq: func(context.Context, *models.RequestContext) PluginResult {
			observed = true
			return ResultContinue()
		}}}
		rc := models.AcquireRequestContext()
		err := NewEngine(auth, trace, policy).Process(expired, rc, func(context.Context, *models.RequestContext) error {
			t.Error("the provider was called")
			return nil
		})
		want := 408
		if !keyValid {
			want = 401
		}
		var apiErr *models.APIError
		if !errors.As(err, &apiErr) || apiErr.Status != want {
			t.Errorf("valid key %v: got %v, want status %d", keyValid, err, want)
		}
		if observed != keyValid {
			t.Errorf("valid key %v: the trace saw the request = %v", keyValid, observed)
		}
		rc.Release()
	}
}

// readOnlyPostPlugin mimics what the real post-parallel plugins do to the
// shared context: direct key lookups plus whole-map range loops over Metadata
// and Timings. It writes nothing.
type readOnlyPostPlugin struct{ name string }

func (p readOnlyPostPlugin) Name() string         { return p.name }
func (p readOnlyPostPlugin) Priority() int        { return 900 }
func (p readOnlyPostPlugin) IsPostParallel() bool { return true }

func (p readOnlyPostPlugin) ProcessRequest(context.Context, *models.RequestContext) PluginResult {
	return ResultContinue()
}

func (p readOnlyPostPlugin) ProcessResponse(_ context.Context, rc *models.RequestContext) PluginResult {
	_ = rc.Metadata["cost"]
	_ = rc.Metadata["cache_status"]
	_, _ = rc.Timings["ttft"]
	for k, v := range rc.Metadata {
		_, _ = k, v
	}
	for k, v := range rc.Timings {
		_, _ = k, v
	}
	return ResultContinue()
}

// TestRunPostPluginsLeavesContextAlone pins the contract that makes every
// post-parallel plugin's unsynchronized reads legal: nothing — plugin or
// engine — writes to the RequestContext while that window is open.
//
// A write there is a concurrent map read/write, which is a Go runtime fatal
// that takes the whole gateway down, so this must never regress. It needs at
// least two plugins: with one, the engine's own bookkeeping is serial with
// that plugin's reads and the bug hides. Run under -race.
func TestRunPostPluginsLeavesContextAlone(t *testing.T) {
	engine := NewEngine(
		readOnlyPostPlugin{name: "alpha"},
		readOnlyPostPlugin{name: "beta"},
		readOnlyPostPlugin{name: "gamma"},
	)

	for i := 0; i < 50; i++ {
		rc := &models.RequestContext{
			RequestID: "req",
			StartTime: time.Now(),
			Metadata:  map[string]string{"cost": "0.01", "cache_status": "miss", "org_id": "org"},
			Timings:   map[string]time.Duration{"ttft": time.Millisecond, "provider": time.Second},
			Errors:    []error{},
		}
		engine.RunPostPlugins(context.Background(), rc)

		// Timings are still recorded — just after the window, not inside it.
		for _, name := range []string{"post_alpha", "post_beta", "post_gamma"} {
			if _, ok := rc.Timings[name]; !ok {
				t.Fatalf("timing %q missing; per-plugin timings must survive the move out of the goroutine", name)
			}
		}
	}
}

// A plugin skipped on a cache hit must not leave a phantom zero timing behind,
// which is the failure mode of pairing durations to plugins by index without
// filtering first.
func TestRunPostPluginsSkipOnCacheHitTimings(t *testing.T) {
	engine := NewEngine(
		readOnlyPostPlugin{name: "alpha"},
		skipOnCacheHitPostPlugin{readOnlyPostPlugin{name: "skipped"}},
		readOnlyPostPlugin{name: "beta"},
	)

	rc := &models.RequestContext{
		RequestID: "req",
		StartTime: time.Now(),
		Metadata:  map[string]string{"cache_status": "hit_semantic"},
		Timings:   map[string]time.Duration{},
		Errors:    []error{},
	}
	rc.Flags.ShortCircuited = true
	rc.Flags.CacheHit = true

	engine.RunPostPlugins(context.Background(), rc)

	if _, ok := rc.Timings["post_skipped"]; ok {
		t.Error("skipped plugin recorded a timing")
	}
	for _, name := range []string{"post_alpha", "post_beta"} {
		if _, ok := rc.Timings[name]; !ok {
			t.Errorf("timing %q missing after a skip", name)
		}
	}
}

func TestRunPostPluginsSkipOnConditionalCacheHit(t *testing.T) {
	engine := NewEngine(
		readOnlyPostPlugin{name: "alpha"},
		skipOnCacheHitPostPlugin{readOnlyPostPlugin{name: "skipped"}},
		readOnlyPostPlugin{name: "beta"},
	)

	rc := &models.RequestContext{
		RequestID: "req-cond",
		StartTime: time.Now(),
		Metadata:  map[string]string{"cache_status": "hit_conditional"},
		Timings:   map[string]time.Duration{},
		Errors:    []error{},
	}
	rc.Flags.ShortCircuited = true
	rc.Flags.CacheHit = true

	engine.RunPostPlugins(context.Background(), rc)

	if _, ok := rc.Timings["post_skipped"]; ok {
		t.Error("skipped plugin ran on conditional cache hit")
	}
	for _, name := range []string{"post_alpha", "post_beta"} {
		if _, ok := rc.Timings[name]; !ok {
			t.Errorf("non-skipping post-plugin %q did not run on conditional cache hit", name)
		}
	}
}

// A miss must never skip: SkipOnCacheHit only applies to short-circuited
// cache hits, so a normal response still runs every post-plugin.
func TestRunPostPluginsNoSkipOnMiss(t *testing.T) {
	engine := NewEngine(
		skipOnCacheHitPostPlugin{readOnlyPostPlugin{name: "skipped"}},
	)

	rc := &models.RequestContext{
		RequestID: "req",
		StartTime: time.Now(),
		Metadata:  map[string]string{"cache_status": "miss"},
		Timings:   map[string]time.Duration{},
		Errors:    []error{},
	}

	engine.RunPostPlugins(context.Background(), rc)

	if _, ok := rc.Timings["post_skipped"]; !ok {
		t.Error("miss: skip-on-cache-hit plugin did not run")
	}
}

type skipOnCacheHitPostPlugin struct{ readOnlyPostPlugin }

func (skipOnCacheHitPostPlugin) ShouldSkipOnCacheHit() bool { return true }

// RunRequestPlugins runs only the plugins named, in priority order, stops at
// the first error and records it on rc, and runs no post-plugin.
func TestRunRequestPluginsRunsOnlyThePluginsNamed(t *testing.T) {
	var order []string
	track := func(name string, result PluginResult) *mockPlugin {
		return &mockPlugin{name: name, priority: map[string]int{"auth": 20, "budget": 40, "guardrails": 50, "logging": 900}[name],
			onReq: func(context.Context, *models.RequestContext) PluginResult {
				order = append(order, name)
				return result
			},
			onResp: func(context.Context, *models.RequestContext) PluginResult {
				order = append(order, "post "+name)
				return ResultContinue()
			}}
	}
	e := NewEngine(track("logging", ResultContinue()), track("guardrails", ResultContinue()),
		track("budget", ResultContinue()), track("auth", ResultContinue()))
	rc := models.AcquireRequestContext()
	defer rc.Release()
	if err := e.RunRequestPlugins(context.Background(), rc, "guardrails", "auth"); err != nil {
		t.Fatal(err)
	}
	if got := strings.Join(order, ","); got != "auth,guardrails" {
		t.Errorf("ran %s, want auth,guardrails", got)
	}

	order = nil
	refusal := models.ErrForbidden("no")
	e = NewEngine(track("auth", ResultError(refusal)), track("guardrails", ResultContinue()))
	rc2 := models.AcquireRequestContext()
	defer rc2.Release()
	if err := e.RunRequestPlugins(context.Background(), rc2, "auth", "guardrails"); err != refusal {
		t.Errorf("error %v, want the auth plugin's", err)
	}
	if got := strings.Join(order, ","); got != "auth" || len(rc2.Errors) != 1 {
		t.Errorf("ran %s with %d errors recorded, want auth alone and its error", got, len(rc2.Errors))
	}
	var none *Engine
	if err := none.RunRequestPlugins(context.Background(), rc2, "auth"); err != nil {
		t.Errorf("a nil engine: %v", err)
	}
}

// syntheticKey has the shape of the key models' redaction tests use; it is
// not a credential.
const syntheticKey = "AIzaSyD-ThisIsTheShapeOfARealGoogleKey_123456"

// A provider that cannot be reached fails with a *url.Error naming the URL it
// called, and a provider that takes its key in the query string puts the key
// in that URL. The failure log goes to the operator's log store, which must
// not hold a provider credential.
func TestEngineProviderFailureLogRedactsCredentials(t *testing.T) {
	var logs bytes.Buffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logs, nil)))
	defer slog.SetDefault(prev)

	keyed := "https://generativelanguage.googleapis.com/v1beta/models/gemini-3-flash-preview:generateContent?key=" + syntheticKey
	transport := &url.Error{Op: "Post", URL: keyed, Err: errors.New("dial tcp 192.0.2.1:443: connect: connection refused")}
	failures := map[string]error{
		"a transport error":         transport,
		"a wrapped transport error": fmt.Errorf("gemini: request failed: %w", transport),
		"a password in the URL":     &url.Error{Op: "Post", URL: "https://user:" + syntheticKey + "@llm.example.test/v1/chat/completions", Err: errors.New("EOF")},
	}

	engine := NewEngine()
	for name, failure := range failures {
		logs.Reset()
		rc := models.AcquireRequestContext()
		rc.EndpointType = "chat"
		err := engine.Process(context.Background(), rc, func(ctx context.Context, rc *models.RequestContext) error {
			return failure
		})
		rc.Release()

		if err == nil {
			t.Fatalf("%s: Process should return the provider's error", name)
		}
		got := logs.String()
		if !strings.Contains(got, "provider call failed") {
			t.Fatalf("%s: no failure log line: %s", name, got)
		}
		if strings.Contains(got, syntheticKey) {
			t.Errorf("%s: the failure log carries the provider credential:\n%s", name, got)
		}
		// The log is for diagnosing the failure, so what is not secret stays.
		if !strings.Contains(got, "llm.example.test") && !strings.Contains(got, "generativelanguage.googleapis.com") {
			t.Errorf("%s: the failure log lost the host it failed to reach:\n%s", name, got)
		}
	}
}

// panicObserver is a parallel post-plugin that panics.
type panicObserver struct{ parallelObserver }

func (p *panicObserver) ProcessResponse(context.Context, *models.RequestContext) PluginResult {
	panic("observer failed")
}

type parallelObserver struct {
	name string
	ran  atomic.Int32
}

func (p *parallelObserver) Name() string         { return p.name }
func (p *parallelObserver) Priority() int        { return 990 }
func (p *parallelObserver) IsPostParallel() bool { return true }
func (p *parallelObserver) ProcessRequest(context.Context, *models.RequestContext) PluginResult {
	return ResultContinue()
}
func (p *parallelObserver) ProcessResponse(context.Context, *models.RequestContext) PluginResult {
	p.ran.Add(1)
	return ResultContinue()
}

// A parallel post-plugin runs on its own goroutine, where an unrecovered panic
// ends the process. The request and the other observers must not notice it.
func TestParallelPostPluginPanicIsContained(t *testing.T) {
	other := &parallelObserver{name: "other"}
	e := NewEngine(&panicObserver{parallelObserver{name: "panics"}}, other)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.RequestID = "req-panic"

	err := e.Process(context.Background(), rc, func(context.Context, *models.RequestContext) error { return nil })
	if err != nil {
		t.Fatalf("Process returned %v, want nil", err)
	}
	if got := other.ran.Load(); got != 1 {
		t.Fatalf("the other observer ran %d times, want 1", got)
	}
}
