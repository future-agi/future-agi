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
	rcA.RoutedModel = "claude-3-5-sonnet"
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
	sem := cache.NewMemorySemanticBackend(cache.NewSemanticStore(64))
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
	rcAdmin.RoutedModel = "claude-3-5-sonnet"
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
		Request:  makeReq("gpt-4o", "explain quantum entanglement clearly."),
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

// A key, or a role, limited to some models gets its own answer from the cache
// again, whatever name the provider gives the model in that answer. The entry is
// judged under the name that admission judged, so an answer of another model
// stays a miss for a caller that may not use it.
func TestCacheHitIsJudgedByTheModelThatAdmissionJudged(t *testing.T) {
	const dated, other = "gpt-4o-2024-08-06", "claude-3-5-sonnet"
	routed := func(rc *models.RequestContext) { rc.RoutedModel = other }
	for _, tc := range []struct {
		name          string
		model, answer string                       // the model asked for and the one the answer names
		served        func(*models.RequestContext) // how the first call was served, nil as asked
		first, second string                       // the models of the two callers' lists
		role          bool                         // the second caller is limited by its role, not by its key
		hit           bool
	}{
		{name: "a dated name", model: "gpt-4o", answer: dated, first: "gpt-4o", second: "gpt-4o", hit: true},
		{name: "a dated name, limited by a role", model: "gpt-4o", answer: dated, second: "gpt-4o", role: true, hit: true},
		{name: "a name without the provider prefix", model: "openai/gpt-4o", answer: "gpt-4o", first: "openai/gpt-4o", second: "openai/gpt-4o", hit: true},
		{name: "a routed model outside the list", model: "gpt-4o", answer: other, served: routed, first: "gpt-4o," + other, second: "gpt-4o"},
		{name: "a routed model outside the role", model: "gpt-4o", answer: other, served: routed, second: "gpt-4o", role: true},
		{name: "a routed model on the list", model: "gpt-4o", answer: other, served: routed, first: "gpt-4o," + other, second: "gpt-4o," + other, hit: true},
		{name: "a scheduled replay's model_override outside the list", model: "gpt-4o", answer: other, served: func(rc *models.RequestContext) {
			rc.Flags.UpstreamOverride = models.UpstreamOverride{Logical: "gpt-4o", Upstream: other}
		}, second: "gpt-4o"},
		{name: "a scheduled replay without the provider prefix", model: "openai/gpt-4o", answer: dated, served: func(rc *models.RequestContext) {
			rc.Flags.UpstreamOverride = models.UpstreamOverride{Logical: "openai/gpt-4o", Upstream: "gpt-4o"}
		}, second: "openai/gpt-4o", hit: true},
		{name: "a scheduled replay's fallback outside the list", model: "gpt-4o", answer: other, served: func(rc *models.RequestContext) { rc.FallbackModel = other }, second: "gpt-4o"},
	} {
		for _, again := range []struct{ prompt, status string }{
			{"summarize quarterly results", "hit_exact"},
			{"summarize quarterly results.", "hit_semantic"},
		} {
			t.Run(tc.name+"/"+again.status, func(t *testing.T) {
				p := New(cache.NewMemoryBackend(cache.NewStore(64)), 5*time.Minute)
				p.SetSemanticStore(cache.NewMemorySemanticBackend(cache.NewSemanticStore(64)))
				p.SetHitPermissionChecker(func(_ context.Context, rc *models.RequestContext, servedModel, _ string) bool {
					allowed := rc.Metadata["role_models"]
					return allowed == "" || allowed == servedModel
				})
				ask := func(prompt, list string, role bool) *models.RequestContext {
					meta := map[string]string{"org_id": "org-1"}
					if role {
						meta["role_models"] = list
					} else if list != "" {
						meta["auth_allowed_models"] = list
					}
					rc := &models.RequestContext{Model: tc.model, Request: makeReq(tc.model, prompt), Metadata: meta}
					p.ProcessRequest(context.Background(), rc)
					return rc
				}

				rc := ask("summarize quarterly results", tc.first, false)
				if rc.Flags.CacheHit {
					t.Fatal("the first call was answered from an empty cache")
				}
				rc.Provider, rc.ResolvedModel = "openai", tc.answer
				rc.Response = makeResp("first-answer")
				rc.Response.Model = tc.answer
				if tc.served != nil {
					tc.served(rc)
				}
				p.ProcessResponse(context.Background(), rc)

				want := "miss"
				if tc.hit {
					want = again.status
				}
				if got := ask(again.prompt, tc.second, tc.role); got.Metadata["cache_status"] != want {
					t.Errorf("the second call: cache status %q, want %q", got.Metadata["cache_status"], want)
				}
			})
		}
	}
}
