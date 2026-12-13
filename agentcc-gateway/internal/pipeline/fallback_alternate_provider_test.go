package pipeline

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// When a plugin refuses only the bound fallback's provider and the handler
// reports another admitted provider for that same fallback model, Engine.Process
// keeps the fallback model unbound even with no later chain entry.
func TestProcessKeepsFallbackModelWhenAlternateProviderIsAdmitted(t *testing.T) {
	plugin := &providerListPlugin{
		mockPlugin: mockPlugin{name: "provider-list", priority: 1},
		allowed:    map[string]bool{"permitted": true},
	}
	var laterSaw string
	later := &mockPlugin{
		name:     "later",
		priority: 2,
		onReq: func(_ context.Context, rc *models.RequestContext) PluginResult {
			laterSaw = rc.Request.Model
			return ResultContinue()
		},
	}
	engine := NewEngine(plugin, later)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "requested"
	rc.Provider = "unlisted"
	rc.FallbackModel = "substitute"
	rc.FallbackRefusal = models.ErrNotFound("model_not_found", "not found")
	rc.Flags.FallbackUsed = true
	rc.Metadata["original_model"] = "requested"
	rc.Metadata["fallback_model"] = "substitute-upstream"
	rc.Request = &models.ChatCompletionRequest{Model: "substitute-upstream"}
	rc.FallbackAlternateProvider = func(allowed func(string) bool) bool {
		return allowed("permitted")
	}

	providerCalled := false
	if err := engine.Process(context.Background(), rc, func(context.Context, *models.RequestContext) error {
		providerCalled = true
		return nil
	}); err != nil || !providerCalled {
		t.Fatalf("alternate provider for bound fallback not tried: err=%v called=%t", err, providerCalled)
	}
	if rc.FallbackModel != "substitute" {
		t.Errorf("FallbackModel = %q, want bound model kept for alternate provider", rc.FallbackModel)
	}
	if !rc.FallbackUnbound {
		t.Error("FallbackUnbound not set after bound provider refusal")
	}
	if rc.RefusedFallbackProvider != "unlisted" {
		t.Errorf("RefusedFallbackProvider = %q, want unlisted", rc.RefusedFallbackProvider)
	}
	if rc.Provider != "" || rc.Flags.FallbackUsed {
		t.Errorf("stale fallback resolution left on rc: provider=%q fallback_used=%t", rc.Provider, rc.Flags.FallbackUsed)
	}
	if laterSaw != "requested" {
		t.Errorf("later plugin saw model %q, want requested", laterSaw)
	}
}

// When every alternate provider for the bound fallback is also refused and no
// later chain entry exists, Engine.Process fails immediately with FallbackRefusal
// before reaching later plugins or the provider.
func TestProcessFailsWhenAlternateProviderIsAlsoRefused(t *testing.T) {
	plugin := &providerListPlugin{
		mockPlugin: mockPlugin{name: "provider-list", priority: 1},
		allowed:    map[string]bool{"permitted": true},
	}
	laterReached := false
	later := &mockPlugin{
		name:     "later",
		priority: 2,
		onReq: func(context.Context, *models.RequestContext) PluginResult {
			laterReached = true
			return ResultShortCircuit(&models.ChatCompletionResponse{})
		},
	}
	engine := NewEngine(plugin, later)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "requested"
	rc.Provider = "unlisted"
	rc.FallbackModel = "substitute"
	primary := models.ErrNotFound("model_not_found", "model \"requested\" not found")
	rc.FallbackRefusal = primary
	rc.FallbackAlternateProvider = func(allowed func(string) bool) bool {
		return allowed("also-unlisted")
	}

	providerCalled := false
	err := engine.Process(context.Background(), rc, func(context.Context, *models.RequestContext) error {
		providerCalled = true
		return nil
	})
	if err != primary || providerCalled || laterReached {
		t.Fatalf("err=%v called=%t later=%t, want primary refusal without reaching later plugins or provider", err, providerCalled, laterReached)
	}
}

// A bound fallback kept for an alternate provider is still checked by later
// ModelAdmission plugins and advances to FallbackCandidates if one refuses it.
func TestProcessAlternateProviderStillCheckedByLaterModelPlugin(t *testing.T) {
	providerPlugin := &providerListPlugin{
		mockPlugin: mockPlugin{name: "provider-list", priority: 1},
		allowed:    map[string]bool{"permitted": true},
	}
	modelPlugin := newModelListPlugin("requested", "second")
	modelPlugin.name, modelPlugin.priority = "model-list", 2
	engine := NewEngine(providerPlugin, modelPlugin)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "requested"
	rc.Provider = "unlisted"
	rc.FallbackModel = "substitute"
	rc.FallbackCandidates = []string{"second"}
	rc.FallbackRefusal = models.ErrNotFound("model_not_found", "not found")
	rc.FallbackAlternateProvider = func(allowed func(string) bool) bool {
		return allowed("permitted")
	}

	providerCalled := false
	if err := engine.Process(context.Background(), rc, func(context.Context, *models.RequestContext) error {
		providerCalled = true
		return nil
	}); err != nil || !providerCalled {
		t.Fatalf("later candidate not used after model plugin refusal: err=%v called=%t", err, providerCalled)
	}
	if rc.FallbackModel != "second" {
		t.Errorf("FallbackModel = %q, want second", rc.FallbackModel)
	}
	if rc.RefusedFallbackProvider != "unlisted" {
		t.Errorf("RefusedFallbackProvider = %q, want unlisted", rc.RefusedFallbackProvider)
	}
}
