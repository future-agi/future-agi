package pipeline

import (
	"bytes"
	"context"
	"log/slog"
	"strings"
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

// A provider's error text can quote the request's own provider key, verbatim
// or in a common key format. The failure log records the error without it on
// every endpoint, and keeps the rest of the message.
func TestEngineProviderFailureLogOmitsProviderKey(t *testing.T) {
	var logs bytes.Buffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logs, nil)))
	defer slog.SetDefault(prev)

	ownKey := "org-provider-credential-" + strings.Repeat("5", 16)
	shapedKey := "sk-ant-api03-" + strings.Repeat("Qx9", 12)

	engine := NewEngine()
	for _, endpoint := range []string{"chat", "embedding", "anthropic_messages", "genai_generate"} {
		for name, key := range map[string]string{"registered": ownKey, "key-shaped": shapedKey} {
			logs.Reset()
			rc := models.AcquireRequestContext()
			rc.EndpointType = endpoint
			rc.AddLogSecrets(ownKey)
			engine.Process(context.Background(), rc, func(ctx context.Context, rc *models.RequestContext) error {
				return &models.APIError{
					Status:  401,
					Type:    models.ErrTypeAuthentication,
					Code:    "provider_authentication_error",
					Message: "invalid x-api-key: " + key,
				}
			})
			rc.Release()

			out := logs.String()
			if !strings.Contains(out, "provider call failed") {
				t.Errorf("%s/%s: no failure log line", endpoint, name)
			}
			if strings.Contains(out, key) {
				t.Errorf("%s/%s: the provider key reached the failure log", endpoint, name)
			}
			if !strings.Contains(out, "invalid x-api-key") {
				t.Errorf("%s/%s: the failure log lost its error detail", endpoint, name)
			}
		}
	}
}

// A request served by a provider from the gateway's own config registers no
// credential on the request. The configured key, which has no common key
// format, is still left out of the failure log.
func TestEngineProviderFailureLogOmitsConfiguredKey(t *testing.T) {
	var logs bytes.Buffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logs, nil)))
	defer slog.SetDefault(prev)

	configKey := "engine-config-credential-" + strings.Repeat("5", 16)
	models.AddConfigSecrets(configKey)

	rc := models.AcquireRequestContext()
	NewEngine().Process(context.Background(), rc, func(ctx context.Context, rc *models.RequestContext) error {
		return &models.APIError{Status: 401, Type: models.ErrTypeAuthentication, Code: "provider_authentication_error", Message: "invalid key " + configKey}
	})
	rc.Release()

	out := logs.String()
	if !strings.Contains(out, "provider call failed") {
		t.Fatal("no failure log line")
	}
	if strings.Contains(out, configKey) {
		t.Error("the configured key reached the failure log")
	}
	if !strings.Contains(out, "invalid key") {
		t.Error("the failure log lost its error detail")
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

type skipOnCacheHitPostPlugin struct{ readOnlyPostPlugin }

func (skipOnCacheHitPostPlugin) ShouldSkipOnCacheHit() bool { return true }
