package pipeline

import (
	"context"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// modelListPlugin admits only the listed models. It reads the team its
// request-side check records, as the role check does.
type modelListPlugin struct {
	mockPlugin
	allowed map[string]bool
	seen    []string
}

func (m *modelListPlugin) AdmitModel(_ context.Context, rc *models.RequestContext, model string) *models.APIError {
	m.seen = append(m.seen, model+"@"+rc.Metadata["team"])
	if !m.allowed[model] {
		return models.ErrForbidden("model not allowed: " + model)
	}
	return nil
}

func newModelListPlugin(allowed ...string) *modelListPlugin {
	p := &modelListPlugin{mockPlugin: mockPlugin{
		name:     "model-list",
		priority: 1,
		onReq: func(_ context.Context, rc *models.RequestContext) PluginResult {
			rc.Metadata["team"] = "synthetic-team"
			return ResultContinue()
		},
	}, allowed: map[string]bool{}}
	for _, m := range allowed {
		p.allowed[m] = true
	}
	return p
}

func TestProcessRefusesFallbackModelAfterPrePlugins(t *testing.T) {
	plugin := newModelListPlugin("requested")
	postRan := false
	observer := &mockPlugin{name: "observer", priority: 2, onResp: func(context.Context, *models.RequestContext) PluginResult {
		postRan = true
		return ResultContinue()
	}}
	engine := NewEngine(plugin, observer)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "requested"
	rc.FallbackModel = "substitute"

	providerCalled := false
	err := engine.Process(context.Background(), rc, func(context.Context, *models.RequestContext) error {
		providerCalled = true
		return nil
	})
	if err == nil || providerCalled {
		t.Fatalf("fallback model the plugins refuse reached the provider: err=%v called=%t", err, providerCalled)
	}
	if apiErr, ok := err.(*models.APIError); !ok || apiErr.Status != 403 {
		t.Fatalf("err = %v, want the plugin's refusal", err)
	}
	if len(plugin.seen) != 1 || plugin.seen[0] != "substitute@synthetic-team" {
		t.Errorf("admission saw %v, want the fallback model after the pre-plugins ran", plugin.seen)
	}
	if !postRan || !rc.Flags.ShortCircuited {
		t.Errorf("refusal did not finish the request: post=%t short=%t", postRan, rc.Flags.ShortCircuited)
	}
}

func TestProcessChecksFallbackModelBeforeLaterShortCircuit(t *testing.T) {
	plugin := newModelListPlugin("requested")
	shortCircuitReached := false
	responder := &mockPlugin{name: "responder", priority: 2, onReq: func(context.Context, *models.RequestContext) PluginResult {
		shortCircuitReached = true
		return ResultShortCircuit(&models.ChatCompletionResponse{})
	}}
	engine := NewEngine(responder, plugin)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "requested"
	rc.FallbackModel = "substitute"

	err := engine.Process(context.Background(), rc, func(context.Context, *models.RequestContext) error { return nil })
	if apiErr, ok := err.(*models.APIError); !ok || apiErr.Status != 403 {
		t.Fatalf("err = %v, want the plugin's refusal", err)
	}
	if shortCircuitReached {
		t.Error("fallback model check did not run at its plugin's place in the order")
	}
}

func TestProcessRefusedFallbackFailsWithFallbackRefusal(t *testing.T) {
	plugin := newModelListPlugin("requested")
	engine := NewEngine(plugin)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "requested"
	rc.FallbackModel = "substitute"
	primary := models.ErrNotFound("model_not_found", "model \"requested\" not found")
	rc.FallbackRefusal = primary

	providerCalled := false
	err := engine.Process(context.Background(), rc, func(context.Context, *models.RequestContext) error {
		providerCalled = true
		return nil
	})
	if err != primary || providerCalled {
		t.Fatalf("err=%v called=%t, want the requested model's own error and no provider call", err, providerCalled)
	}
	if strings.Contains(err.Error(), "substitute") {
		t.Errorf("error names the fallback model the caller did not ask for: %v", err)
	}
}

func TestProcessMovesToNextAdmittedFallbackCandidate(t *testing.T) {
	plugin := newModelListPlugin("requested", "second")
	engine := NewEngine(plugin)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "requested"
	rc.FallbackModel = "substitute"
	rc.FallbackCandidates = []string{"third", "second"}
	rc.FallbackRefusal = models.ErrNotFound("model_not_found", "not found")

	providerCalled := false
	if err := engine.Process(context.Background(), rc, func(context.Context, *models.RequestContext) error {
		providerCalled = true
		return nil
	}); err != nil || !providerCalled {
		t.Fatalf("admitted candidate not used: err=%v called=%t", err, providerCalled)
	}
	if rc.FallbackModel != "second" {
		t.Errorf("FallbackModel = %q, want the first admitted candidate", rc.FallbackModel)
	}
}

func TestProcessFallbackCandidatePassesEarlierModelChecks(t *testing.T) {
	first := newModelListPlugin("requested", "substitute", "third")
	second := newModelListPlugin("requested", "second", "third")
	second.name, second.priority = "second", 2
	engine := NewEngine(first, second)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "requested"
	rc.FallbackModel = "substitute"
	rc.FallbackCandidates = []string{"second", "third"}

	if err := engine.Process(context.Background(), rc, func(context.Context, *models.RequestContext) error { return nil }); err != nil {
		t.Fatalf("candidate both checks admit refused: %v", err)
	}
	if rc.FallbackModel != "third" {
		t.Errorf("FallbackModel = %q, want the candidate every check run so far admits", rc.FallbackModel)
	}
}

// providerListPlugin admits only the listed providers.
type providerListPlugin struct {
	mockPlugin
	allowed map[string]bool
}

func (p *providerListPlugin) AdmitProvider(_ context.Context, _ *models.RequestContext, provider string) *models.APIError {
	if !p.allowed[provider] {
		return models.ErrForbidden("provider not allowed: " + provider)
	}
	return nil
}

func TestAdmitProviderReturnsRefusal(t *testing.T) {
	plugin := &providerListPlugin{mockPlugin: mockPlugin{name: "provider-list", priority: 1}, allowed: map[string]bool{"allowed": true}}
	engine := NewEngine(plugin)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	if err := engine.AdmitProvider(context.Background(), rc, "allowed"); err != nil {
		t.Fatalf("allowed provider refused: %s", err.Message)
	}
	if err := engine.AdmitProvider(context.Background(), rc, "other"); err == nil || err.Status != 403 {
		t.Fatalf("provider outside the list admitted: %+v", err)
	}
	var nilEngine *Engine
	if err := nilEngine.AdmitProvider(context.Background(), rc, "other"); err != nil {
		t.Fatal("nil engine refused")
	}
}

func TestProcessRefusedFallbackProviderMovesToNextCandidate(t *testing.T) {
	plugin := &providerListPlugin{mockPlugin: mockPlugin{name: "provider-list", priority: 1}, allowed: map[string]bool{"permitted": true}}
	var laterSaw string
	later := &mockPlugin{name: "later", priority: 2, onReq: func(_ context.Context, rc *models.RequestContext) PluginResult {
		laterSaw = rc.Request.Model
		return ResultContinue()
	}}
	engine := NewEngine(plugin, later)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "requested"
	rc.Provider = "unlisted"
	rc.FallbackModel = "substitute"
	rc.FallbackCandidates = []string{"second"}
	rc.FallbackRefusal = models.ErrNotFound("model_not_found", "not found")
	rc.Request = &models.ChatCompletionRequest{Model: "substitute-upstream"}

	providerCalled := false
	if err := engine.Process(context.Background(), rc, func(context.Context, *models.RequestContext) error {
		providerCalled = true
		return nil
	}); err != nil || !providerCalled {
		t.Fatalf("admitted candidate not used: err=%v called=%t", err, providerCalled)
	}
	if rc.FallbackModel != "second" {
		t.Errorf("FallbackModel = %q, want the next candidate", rc.FallbackModel)
	}
	// Later plugins, the cache among them, do not see the refused model's name.
	if laterSaw != "requested" {
		t.Errorf("later plugin saw model %q, want the requested model's name", laterSaw)
	}
}

func TestProcessRefusedFallbackProviderFailsWithFallbackRefusal(t *testing.T) {
	plugin := &providerListPlugin{mockPlugin: mockPlugin{name: "provider-list", priority: 1}, allowed: map[string]bool{"permitted": true}}
	engine := NewEngine(plugin)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "requested"
	rc.Provider = "unlisted"
	rc.FallbackModel = "substitute"
	primary := models.ErrNotFound("model_not_found", "model \"requested\" not found")
	rc.FallbackRefusal = primary

	providerCalled := false
	err := engine.Process(context.Background(), rc, func(context.Context, *models.RequestContext) error {
		providerCalled = true
		return nil
	})
	if err != primary || providerCalled {
		t.Fatalf("err=%v called=%t, want the requested model's own error and no provider call", err, providerCalled)
	}
	if strings.Contains(err.Error(), "unlisted") {
		t.Errorf("error names the fallback's provider: %v", err)
	}
}

// Once another candidate replaces the bound fallback, the provider resolved
// for the bound one is no longer checked: the handler resolves it again.
func TestProcessChecksProviderOnlyForBoundFallback(t *testing.T) {
	modelPlugin := newModelListPlugin("requested", "second")
	providerPlugin := &providerListPlugin{mockPlugin: mockPlugin{name: "provider-list", priority: 2}, allowed: map[string]bool{}}
	engine := NewEngine(modelPlugin, providerPlugin)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "requested"
	rc.Provider = "resolved-for-substitute"
	rc.FallbackModel = "substitute"
	rc.FallbackCandidates = []string{"second"}

	if err := engine.Process(context.Background(), rc, func(context.Context, *models.RequestContext) error { return nil }); err != nil {
		t.Fatalf("replaced fallback's provider still checked: %v", err)
	}
	if rc.FallbackModel != "second" {
		t.Errorf("FallbackModel = %q, want the next candidate", rc.FallbackModel)
	}
}

// A chain that names the bound fallback again does not bring back the
// provider a check refused for it: the repeated entry is held to the provider
// checks run so far, and the request is marked so the handler never calls the
// bound provider.
func TestProcessRepeatedBoundFallbackKeepsProviderRefusal(t *testing.T) {
	providerPlugin := &providerListPlugin{mockPlugin: mockPlugin{name: "provider-list", priority: 1}, allowed: map[string]bool{"permitted": true}}
	modelPlugin := newModelListPlugin("requested", "substitute")
	modelPlugin.name, modelPlugin.priority = "model-list", 2
	engine := NewEngine(providerPlugin, modelPlugin)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "requested"
	rc.Provider = "unlisted"
	rc.FallbackModel = "substitute"
	// The chain is [substitute, second, substitute]; the handler offers the
	// entries after the bound one.
	rc.FallbackCandidates = []string{"second", "substitute"}
	primary := models.ErrNotFound("model_not_found", "model \"requested\" not found")
	rc.FallbackRefusal = primary

	providerCalled := false
	err := engine.Process(context.Background(), rc, func(context.Context, *models.RequestContext) error {
		providerCalled = true
		return nil
	})
	if err != primary || providerCalled {
		t.Fatalf("err=%v called=%t, want the requested model's own error and no provider call", err, providerCalled)
	}
	if !rc.FallbackUnbound {
		t.Error("FallbackUnbound not set after the bound fallback's provider was refused")
	}
	if rc.RefusedFallbackProvider != "unlisted" {
		t.Errorf("RefusedFallbackProvider = %q, want the refused bound provider", rc.RefusedFallbackProvider)
	}
}

// Replacing the bound fallback for its model marks the request unbound but
// does not record its provider as refused: another fallback may still use it.
func TestProcessModelRefusalDoesNotRecordProviderRefusal(t *testing.T) {
	modelPlugin := newModelListPlugin("requested", "second")
	providerPlugin := &providerListPlugin{mockPlugin: mockPlugin{name: "provider-list", priority: 2}, allowed: map[string]bool{"resolved-for-substitute": true}}
	engine := NewEngine(modelPlugin, providerPlugin)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "requested"
	rc.Provider = "resolved-for-substitute"
	rc.FallbackModel = "substitute"
	rc.FallbackCandidates = []string{"second"}

	if err := engine.Process(context.Background(), rc, func(context.Context, *models.RequestContext) error { return nil }); err != nil {
		t.Fatalf("admitted candidate refused: %v", err)
	}
	if !rc.FallbackUnbound {
		t.Error("FallbackUnbound not set after the bound fallback was replaced")
	}
	if rc.RefusedFallbackProvider != "" {
		t.Errorf("RefusedFallbackProvider = %q after a model refusal, want none", rc.RefusedFallbackProvider)
	}
}

// A response a later plugin serves without a provider call, such as a cache
// hit, after the bound fallback was replaced does not carry the provider or
// fallback notes recorded for the replaced one.
func TestProcessReplacedFallbackLeavesNoResolutionBehind(t *testing.T) {
	plugin := newModelListPlugin("requested", "second")
	responder := &mockPlugin{name: "responder", priority: 2, onReq: func(context.Context, *models.RequestContext) PluginResult {
		return ResultShortCircuit(&models.ChatCompletionResponse{})
	}}
	engine := NewEngine(plugin, responder)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "requested"
	rc.Provider = "resolved-for-substitute"
	rc.FallbackModel = "substitute"
	rc.FallbackCandidates = []string{"second"}
	rc.Flags.FallbackUsed = true
	rc.Metadata["original_model"] = "requested"
	rc.Metadata["fallback_model"] = "substitute-upstream"
	rc.Request = &models.ChatCompletionRequest{Model: "substitute-upstream"}

	providerCalled := false
	if err := engine.Process(context.Background(), rc, func(context.Context, *models.RequestContext) error {
		providerCalled = true
		return nil
	}); err != nil || providerCalled {
		t.Fatalf("err=%v called=%t, want the later plugin's response", err, providerCalled)
	}
	if rc.Provider != "" {
		t.Errorf("Provider = %q, want none for a response no provider served", rc.Provider)
	}
	if rc.Flags.FallbackUsed {
		t.Error("FallbackUsed still set for the replaced fallback")
	}
	for _, key := range []string{"original_model", "fallback_model"} {
		if v, ok := rc.Metadata[key]; ok {
			t.Errorf("metadata %s = %q still describes the replaced fallback", key, v)
		}
	}
}

func TestProcessAdmitsAllowedFallbackModel(t *testing.T) {
	plugin := newModelListPlugin("requested", "substitute")
	engine := NewEngine(plugin)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "requested"
	rc.FallbackModel = "substitute"

	providerCalled := false
	if err := engine.Process(context.Background(), rc, func(context.Context, *models.RequestContext) error {
		providerCalled = true
		return nil
	}); err != nil || !providerCalled {
		t.Fatalf("allowed fallback model refused: err=%v called=%t", err, providerCalled)
	}
}

func TestProcessWithoutFallbackModelSkipsAdmission(t *testing.T) {
	plugin := newModelListPlugin()
	engine := NewEngine(plugin)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "requested"
	if err := engine.Process(context.Background(), rc, func(context.Context, *models.RequestContext) error { return nil }); err != nil {
		t.Fatalf("request without a fallback model refused: %v", err)
	}
	if len(plugin.seen) != 0 {
		t.Errorf("admission ran without a fallback model: %v", plugin.seen)
	}
}

func TestAdmitModelReturnsFirstRefusal(t *testing.T) {
	first := newModelListPlugin("a")
	second := newModelListPlugin("a", "b")
	second.name, second.priority = "second", 2
	engine := NewEngine(second, first)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	if err := engine.AdmitModel(context.Background(), rc, "a"); err != nil {
		t.Fatalf("model every plugin allows refused: %s", err.Message)
	}
	if err := engine.AdmitModel(context.Background(), rc, "b"); err == nil {
		t.Fatal("model one plugin refuses admitted")
	}
	if len(second.seen) != 1 {
		t.Errorf("later plugin ran after a refusal: %v", second.seen)
	}
	var nilEngine *Engine
	if err := nilEngine.AdmitModel(context.Background(), rc, "b"); err != nil {
		t.Fatal("nil engine refused")
	}
}
