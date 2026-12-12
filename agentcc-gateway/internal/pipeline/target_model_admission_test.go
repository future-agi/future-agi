package pipeline

import (
	"bytes"
	"context"
	"log/slog"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

type accessGateModelPlugin struct {
	*modelListPlugin
}

func (a *accessGateModelPlugin) IsAccessGate() bool { return true }

func TestProcessRefusesDisallowedTargetOverrideAtPluginPriority(t *testing.T) {
	plugin := newModelListPlugin("alias")
	shortCircuitReached := false
	responder := &mockPlugin{name: "responder", priority: 2, onReq: func(context.Context, *models.RequestContext) PluginResult {
		shortCircuitReached = true
		return ResultShortCircuit(&models.ChatCompletionResponse{})
	}}
	postRan := false
	observer := &mockPlugin{name: "observer", priority: 3, onResp: func(context.Context, *models.RequestContext) PluginResult {
		postRan = true
		return ResultContinue()
	}}
	engine := NewEngine(responder, plugin, observer)

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "alias"
	rc.Flags.UpstreamOverride = models.UpstreamOverride{Logical: "alias", Upstream: "restricted-target"}

	providerCalled := false
	err := engine.Process(context.Background(), rc, func(context.Context, *models.RequestContext) error {
		providerCalled = true
		return nil
	})
	if err == nil || providerCalled {
		t.Fatalf("disallowed target override reached provider: err=%v called=%t", err, providerCalled)
	}
	apiErr, ok := err.(*models.APIError)
	if !ok || apiErr.Status != 403 || apiErr.Code != "permission_denied" {
		t.Fatalf("err = %v, want direct 403 permission_denied", err)
	}
	if shortCircuitReached {
		t.Error("target override check did not run before later short-circuit plugin")
	}
	if !postRan || !rc.Flags.ShortCircuited {
		t.Errorf("denial did not finish the request: post=%t short=%t", postRan, rc.Flags.ShortCircuited)
	}
}

func TestProcessAdmitsPermittedTargetOverride(t *testing.T) {
	plugin := newModelListPlugin("alias", "allowed-target")
	engine := NewEngine(plugin)

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "alias"
	rc.Flags.UpstreamOverride = models.UpstreamOverride{Logical: "alias", Upstream: "allowed-target"}

	providerCalled := false
	if err := engine.Process(context.Background(), rc, func(context.Context, *models.RequestContext) error {
		providerCalled = true
		return nil
	}); err != nil || !providerCalled {
		t.Fatalf("permitted target override denied: err=%v called=%t", err, providerCalled)
	}
}

func TestCheckAccessRefusesDisallowedTargetOverride(t *testing.T) {
	gate := &accessGateModelPlugin{modelListPlugin: newModelListPlugin("alias")}
	engine := NewEngine(gate)

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "alias"
	rc.Flags.UpstreamOverride = models.UpstreamOverride{Logical: "alias", Upstream: "restricted-target"}

	err := engine.CheckAccess(context.Background(), rc)
	if err == nil || err.Status != 403 || err.Code != "permission_denied" {
		t.Fatalf("CheckAccess = %v, want 403 permission_denied", err)
	}

	gate.allowed["restricted-target"] = true
	if err := engine.CheckAccess(context.Background(), rc); err != nil {
		t.Fatalf("CheckAccess denied permitted target: %v", err)
	}
}

func TestProcessRefusesDisallowedFallbackTargetOverrideWithoutLeakingDetails(t *testing.T) {
	var logs bytes.Buffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logs, &slog.HandlerOptions{Level: slog.LevelWarn})))
	t.Cleanup(func() { slog.SetDefault(prev) })

	plugin := newModelListPlugin("requested", "fallback-alias")
	engine := NewEngine(plugin)

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "requested"
	rc.Provider = "shared"
	rc.FallbackModel = "fallback-alias"
	rc.Flags.UpstreamOverride = models.UpstreamOverride{Logical: "fallback-alias", Upstream: "secret-upstream"}
	primary := models.ErrNotFound("model_not_found", `model "requested" not found`)
	rc.FallbackRefusal = primary

	providerCalled := false
	err := engine.Process(context.Background(), rc, func(context.Context, *models.RequestContext) error {
		providerCalled = true
		return nil
	})
	if err != primary || providerCalled {
		t.Fatalf("err=%v called=%t, want requested-model refusal and no provider call", err, providerCalled)
	}
	if strings.Contains(err.Error(), "secret-upstream") || strings.Contains(err.Error(), "fallback-alias") {
		t.Errorf("caller error names internal fallback details: %v", err)
	}
	if !strings.Contains(logs.String(), "secret-upstream") {
		t.Errorf("warning log did not record target denial details: %s", logs.String())
	}
}
