package ratelimit

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A model has one limit and one count per organization, however a request names
// it: gpt-4o and openai/gpt-4o, sent to the provider "openai", are one model.

const modelNameOrg = "org-model-names"

func modelNamePlugin(t *testing.T, rl *tenant.RateLimitConfig) *Plugin {
	t.Helper()
	rl.Enabled = true
	store := tenant.NewStore()
	store.Set(modelNameOrg, &tenant.OrgConfig{RateLimiting: rl})
	p := r7Plugin()
	t.Cleanup(p.Stop)
	p.SetTenantStore(store)
	return p
}

// modelNameRC is a request that names model and goes to provider, as routed
// when a routing override renamed it.
func modelNameRC(model, provider, routed string) *models.RequestContext {
	rc := r7RC(modelNameOrg, "k1", model)
	rc.Provider, rc.RoutedModel = provider, routed
	return rc
}

func TestModelLimitCountsBothNamesOfAModelTogether(t *testing.T) {
	type call struct{ model, provider, routed string }
	for _, tc := range []struct {
		name  string
		first call
		then  call
	}{
		{"with the provider, then without", call{"openai/gpt-4o", "openai", ""}, call{"gpt-4o", "openai", ""}},
		{"without the provider, then with", call{"gpt-4o", "openai", ""}, call{"openai/gpt-4o", "openai", ""}},
		{"provider in capitals", call{"OpenAI/gpt-4o", "openai", ""}, call{"gpt-4o", "openai", ""}},
		{"a model name with a slash", call{"openrouter/deepseek/deepseek-r1", "openrouter", ""}, call{"deepseek/deepseek-r1", "openrouter", ""}},
		{"renamed by a routing override", call{"fast", "openai", "openai/gpt-4o"}, call{"gpt-4o", "openai", ""}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := modelNamePlugin(t, &tenant.RateLimitConfig{PerModelRPM: 1})
			ctx := context.Background()
			r7Allowed(t, "first", p.ProcessRequest(ctx, modelNameRC(tc.first.model, tc.first.provider, tc.first.routed)))
			res := p.ProcessRequest(ctx, modelNameRC(tc.then.model, tc.then.provider, tc.then.routed))
			r7Refused(t, "second", res, "per_model_rpm")
			if got := res.Error.Headers["x-agentcc-ratelimit-scope"]; got != "model:"+tc.then.model {
				t.Errorf("scope header = %q, want the name the request sent, model:%s", got, tc.then.model)
			}
		})
	}
}

// An ending that routing cut off the name (gpt-4o:floor) names the same model. A
// limit set for the name with the ending still wins, and a name that routing
// kept whole, because a provider lists it so, is a model of its own.
func TestModelLimitCountsAnEndingRoutingCuts(t *testing.T) {
	sent := func(model, variant string) *models.RequestContext {
		rc := modelNameRC(model, "openai", "")
		if variant != "" {
			rc.Metadata["routing_variant"] = variant
		}
		return rc
	}
	ctx := context.Background()
	for _, set := range []map[string]*tenant.RateLimitBucket{nil, {"gpt-4o": {RPM: 1}}, {"openai/gpt-4o": {RPM: 1}}} {
		p := modelNamePlugin(t, &tenant.RateLimitConfig{PerModelRPM: 1, Models: set})
		r7Allowed(t, "gpt-4o", p.ProcessRequest(ctx, sent("gpt-4o", "")))
		for _, name := range []string{"gpt-4o:nitro", "openai/gpt-4o:nitro"} {
			r7Refused(t, name, p.ProcessRequest(ctx, sent(name, "nitro")), "per_model_rpm")
		}
		r7Refused(t, "gpt-4o:floor", p.ProcessRequest(ctx, sent("gpt-4o:floor", "floor")), "per_model_rpm")
		r7Allowed(t, "a name kept whole", p.ProcessRequest(ctx, sent("gpt-4o:nitro", "")))
	}

	p := modelNamePlugin(t, &tenant.RateLimitConfig{Models: map[string]*tenant.RateLimitBucket{
		"gpt-4o": {RPM: 1}, "openai/gpt-4o:nitro": {RPM: 2},
	}})
	r7Allowed(t, "gpt-4o", p.ProcessRequest(ctx, sent("gpt-4o", "")))
	r7Allowed(t, "gpt-4o:nitro", p.ProcessRequest(ctx, sent("gpt-4o:nitro", "nitro")))
	r7Allowed(t, "openai/gpt-4o:nitro", p.ProcessRequest(ctx, sent("openai/gpt-4o:nitro", "nitro")))
	r7Refused(t, "gpt-4o:nitro again", p.ProcessRequest(ctx, sent("gpt-4o:nitro", "nitro")), "per_model_rpm")
}

// One model has one count, whichever provider serves it.
func TestModelLimitCountsAModelOfTwoProvidersOnce(t *testing.T) {
	p := modelNamePlugin(t, &tenant.RateLimitConfig{PerModelRPM: 1})
	ctx := context.Background()
	r7Allowed(t, "openai/gpt-4o", p.ProcessRequest(ctx, modelNameRC("openai/gpt-4o", "openai", "")))
	r7Refused(t, "azure/gpt-4o", p.ProcessRequest(ctx, modelNameRC("azure/gpt-4o", "azure", "")), "per_model_rpm")
}

// Names that differ by more than the provider in front stay two models.
func TestModelLimitKeepsOtherNamesApart(t *testing.T) {
	for _, tc := range []struct{ name, first, firstProvider, then, thenProvider string }{
		{"another model", "openai/gpt-4o", "openai", "gpt-4o-mini", "openai"},
		{"a prefix that is not the provider", "deepseek/deepseek-r1", "openrouter", "deepseek-r1", "groq"},
		{"the provider's name alone", "openai/", "openai", "openai", "openai"},
		{"no provider known", "openai/gpt-4o", "", "gpt-4o", ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := modelNamePlugin(t, &tenant.RateLimitConfig{PerModelRPM: 1})
			ctx := context.Background()
			r7Allowed(t, "first", p.ProcessRequest(ctx, modelNameRC(tc.first, tc.firstProvider, "")))
			r7Allowed(t, "second", p.ProcessRequest(ctx, modelNameRC(tc.then, tc.thenProvider, "")))
		})
	}
}

// A request that a routing override renames only by the provider in front is one
// request of one model: it counts once.
func TestModelLimitCountsARequestOnce(t *testing.T) {
	p := modelNamePlugin(t, &tenant.RateLimitConfig{PerModelRPM: 2})
	ctx := context.Background()
	r7Allowed(t, "first", p.ProcessRequest(ctx, modelNameRC("gpt-4o", "openai", "openai/gpt-4o")))
	r7Allowed(t, "second", p.ProcessRequest(ctx, modelNameRC("gpt-4o", "openai", "openai/gpt-4o")))
	r7Refused(t, "third", p.ProcessRequest(ctx, modelNameRC("gpt-4o", "openai", "openai/gpt-4o")), "per_model_rpm")
}

// A limit set for one model holds however the request names the model, and its
// use is reported under the name the limit was set for.
func TestModelLimitSetForEitherName(t *testing.T) {
	for _, set := range []string{"gpt-4o", "openai/gpt-4o"} {
		t.Run(set, func(t *testing.T) {
			p := modelNamePlugin(t, &tenant.RateLimitConfig{Models: map[string]*tenant.RateLimitBucket{set: {RPM: 1}}})
			ctx := context.Background()
			r7Allowed(t, "openai/gpt-4o", p.ProcessRequest(ctx, modelNameRC("openai/gpt-4o", "openai", "")))
			r7Refused(t, "gpt-4o", p.ProcessRequest(ctx, modelNameRC("gpt-4o", "openai", "")), "per_model_rpm")
			r7Allowed(t, "another model", p.ProcessRequest(ctx, modelNameRC("gpt-4o-mini", "openai", "")))

			snap, err := p.UsageSnapshot(ctx, modelNameOrg)
			if err != nil {
				t.Fatal(err)
			}
			if _, ok := snap.Models[set]; !ok || len(snap.Models) != 1 {
				t.Fatalf("usage of models = %+v, want one entry for %s", snap.Models, set)
			}
		})
	}
}

// Settings that hold a limit for each of the two names keep both.
func TestModelLimitSetForBothNamesKeepsBoth(t *testing.T) {
	p := modelNamePlugin(t, &tenant.RateLimitConfig{Models: map[string]*tenant.RateLimitBucket{
		"gpt-4o": {RPM: 1}, "openai/gpt-4o": {RPM: 2},
	}})
	ctx := context.Background()
	r7Allowed(t, "gpt-4o", p.ProcessRequest(ctx, modelNameRC("gpt-4o", "openai", "")))
	r7Refused(t, "gpt-4o again", p.ProcessRequest(ctx, modelNameRC("gpt-4o", "openai", "")), "per_model_rpm")
	r7Allowed(t, "openai/gpt-4o", p.ProcessRequest(ctx, modelNameRC("openai/gpt-4o", "openai", "")))
	r7Allowed(t, "openai/gpt-4o again", p.ProcessRequest(ctx, modelNameRC("openai/gpt-4o", "openai", "")))
}
