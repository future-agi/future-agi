package cache

import (
	"context"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

func TestCacheServedOriginReChecksPermissionsOnHit(t *testing.T) {
	store := cache.NewMemoryBackend(cache.NewStore(64))
	p := New(store, 5*time.Minute)

	makeRC := func(allowedModels, allowedProviders string) *models.RequestContext {
		meta := map[string]string{"org_id": "org-1"}
		if allowedModels != "" {
			meta["auth_allowed_models"] = allowedModels
		}
		if allowedProviders != "" {
			meta["auth_allowed_providers"] = allowedProviders
		}
		return &models.RequestContext{
			Model:    "gpt-4o",
			Request:  makeReq("gpt-4o", "summarize quarterly results"),
			Metadata: meta,
		}
	}

	// Caller A requests gpt-4o, misses, and fallback serves claude-3-5-sonnet on anthropic.
	rcA := makeRC("gpt-4o,claude-3-5-sonnet", "openai,anthropic")
	if res := p.ProcessRequest(context.Background(), rcA); res.Action != pipeline.Continue {
		t.Fatalf("caller A initial lookup = %v, want Continue (miss)", res.Action)
	}
	rcA.Provider = "anthropic"
	rcA.ResolvedModel = "claude-3-5-sonnet"
	rcA.Response = makeResp("fallback-answer")
	rcA.Response.Model = "claude-3-5-sonnet"
	p.ProcessResponse(context.Background(), rcA)

	// Caller B is allowed gpt-4o on openai, NOT claude-3-5-sonnet: must miss.
	rcBModel := makeRC("gpt-4o", "openai,anthropic")
	if res := p.ProcessRequest(context.Background(), rcBModel); res.Action != pipeline.Continue || rcBModel.Flags.CacheHit {
		t.Fatalf("caller B (disallowed served model): action=%v hit=%v, want miss", res.Action, rcBModel.Flags.CacheHit)
	}
	if rcBModel.Metadata["cache_status"] != "miss" {
		t.Fatalf("caller B (disallowed served model) status = %q, want miss", rcBModel.Metadata["cache_status"])
	}

	// Caller B2 is allowed the model but NOT provider anthropic: must miss.
	rcBProvider := makeRC("gpt-4o,claude-3-5-sonnet", "openai")
	if res := p.ProcessRequest(context.Background(), rcBProvider); res.Action != pipeline.Continue || rcBProvider.Flags.CacheHit {
		t.Fatalf("caller B2 (disallowed served provider): action=%v hit=%v, want miss", res.Action, rcBProvider.Flags.CacheHit)
	}

	// Caller C is allowed both claude-3-5-sonnet and anthropic: must hit, with markers stripped.
	rcC := makeRC("gpt-4o,claude-3-5-sonnet", "openai,anthropic")
	resC := p.ProcessRequest(context.Background(), rcC)
	if resC.Action != pipeline.ShortCircuit || !rcC.Flags.CacheHit || rcC.Response == nil {
		t.Fatalf("caller C: action=%v hit=%v resp=%v, want exact cache hit", resC.Action, rcC.Flags.CacheHit, rcC.Response)
	}
	if rcC.Response.ID != "fallback-answer" {
		t.Fatalf("caller C resp.ID = %q, want fallback-answer", rcC.Response.ID)
	}
	if _, leaked := rcC.Response.Extra[servedModelField]; leaked {
		t.Fatalf("caller C response leaked %s", servedModelField)
	}
	if _, leaked := rcC.Response.Extra[servedProviderField]; leaked {
		t.Fatalf("caller C response leaked %s", servedProviderField)
	}

	// Subsequent Caller B still misses (stored entry retained its served origin markers).
	rcBAgain := makeRC("gpt-4o", "openai")
	if res := p.ProcessRequest(context.Background(), rcBAgain); res.Action != pipeline.Continue || rcBAgain.Flags.CacheHit {
		t.Fatalf("caller B after C hit: action=%v hit=%v, want miss", res.Action, rcBAgain.Flags.CacheHit)
	}
}

func TestCacheServedOriginReChecksRBACCheckerOnExactAndSemanticHit(t *testing.T) {
	store := cache.NewMemoryBackend(cache.NewStore(64))
	sem := cache.NewMemorySemanticBackend(cache.NewSemanticStore(0.80, 64, 64))
	p := New(store, 5*time.Minute)
	p.SetSemanticStore(sem)
	p.SetHitPermissionChecker(func(_ context.Context, rc *models.RequestContext, servedModel, servedProvider string) bool {
		role := rc.Metadata["rbac_role"]
		if role == "restricted" && (servedModel == "claude-3-5-sonnet" || servedProvider == "anthropic") {
			return false
		}
		return true
	})

	// Seed entry as admin role via fallback to anthropic/claude-3-5-sonnet.
	rcAdmin := &models.RequestContext{
		Model:    "gpt-4o",
		Request:  makeReq("gpt-4o", "explain quantum entanglement clearly"),
		Metadata: map[string]string{"org_id": "org-1", "rbac_role": "admin"},
	}
	p.ProcessRequest(context.Background(), rcAdmin)
	rcAdmin.Provider = "anthropic"
	rcAdmin.ResolvedModel = "claude-3-5-sonnet"
	rcAdmin.Response = makeResp("entanglement-answer")
	rcAdmin.Response.Model = "claude-3-5-sonnet"
	p.ProcessResponse(context.Background(), rcAdmin)

	// Restricted role must miss on exact match.
	rcRestrictedExact := &models.RequestContext{
		Model:    "gpt-4o",
		Request:  makeReq("gpt-4o", "explain quantum entanglement clearly"),
		Metadata: map[string]string{"org_id": "org-1", "rbac_role": "restricted"},
	}
	if res := p.ProcessRequest(context.Background(), rcRestrictedExact); res.Action != pipeline.Continue || rcRestrictedExact.Flags.CacheHit {
		t.Fatalf("restricted role exact lookup: action=%v hit=%v, want miss", res.Action, rcRestrictedExact.Flags.CacheHit)
	}

	// Restricted role must also miss on semantic match.
	rcRestrictedSem := &models.RequestContext{
		Model:    "gpt-4o",
		Request:  makeReq("gpt-4o", "explain quantum entanglement clearly please"),
		Metadata: map[string]string{"org_id": "org-1", "rbac_role": "restricted"},
	}
	if res := p.ProcessRequest(context.Background(), rcRestrictedSem); res.Action != pipeline.Continue || rcRestrictedSem.Flags.CacheHit {
		t.Fatalf("restricted role semantic lookup: action=%v hit=%v, want miss", res.Action, rcRestrictedSem.Flags.CacheHit)
	}

	// Allowed role hits on exact match.
	rcAllowed := &models.RequestContext{
		Model:    "gpt-4o",
		Request:  makeReq("gpt-4o", "explain quantum entanglement clearly"),
		Metadata: map[string]string{"org_id": "org-1", "rbac_role": "member"},
	}
	if res := p.ProcessRequest(context.Background(), rcAllowed); res.Action != pipeline.ShortCircuit || !rcAllowed.Flags.CacheHit {
		t.Fatalf("allowed role exact lookup: action=%v hit=%v, want hit", res.Action, rcAllowed.Flags.CacheHit)
	}
}
