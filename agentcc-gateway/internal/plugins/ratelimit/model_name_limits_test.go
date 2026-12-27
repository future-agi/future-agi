package ratelimit

import (
	"context"
	"fmt"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A model of one provider has one limit and one count per organization, however a
// request names it: gpt-4o and openai/gpt-4o, sent to the provider "openai".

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

// eachModel is a limit of requests per minute for each model, by which the names of one
// model count together. The older per_model_rpm alone does not
// (TestPerModelRPMAloneCountsEachName).
func eachModel(rpm int) *tenant.RateLimitConfig {
	return &tenant.RateLimitConfig{Defaults: &tenant.RateLimitDefaults{Model: &tenant.RateLimitBucket{RPM: rpm}}}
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
			p := modelNamePlugin(t, eachModel(1))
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
		rl := eachModel(1)
		rl.Models = set
		p := modelNamePlugin(t, rl)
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

// Two providers that requests name have a count each. Requests that send the plain
// name count together too, whichever provider serves them.
func TestModelLimitCountsEachNamedProviderApart(t *testing.T) {
	ctx := context.Background()
	sent := func(p *Plugin, model, provider string) pipeline.PluginResult {
		return p.ProcessRequest(ctx, modelNameRC(model, provider, ""))
	}
	for _, rl := range []tenant.RateLimitConfig{
		*eachModel(2),
		{Models: map[string]*tenant.RateLimitBucket{"gpt-4o": {RPM: 2}}},
	} {
		p := modelNamePlugin(t, &rl)
		for range 2 {
			r7Allowed(t, "openai/gpt-4o", sent(p, "openai/gpt-4o", "openai"))
			r7Allowed(t, "azure/gpt-4o", sent(p, "azure/gpt-4o", "azure"))
		}
		r7Refused(t, "openai/gpt-4o again", sent(p, "openai/gpt-4o", "openai"), "per_model_rpm")
		r7Refused(t, "azure/gpt-4o again", sent(p, "azure/gpt-4o", "azure"), "per_model_rpm")

		p = modelNamePlugin(t, &rl)
		r7Allowed(t, "gpt-4o on openai", sent(p, "gpt-4o", "openai"))
		r7Allowed(t, "gpt-4o on azure", sent(p, "gpt-4o", "azure"))
		r7Refused(t, "gpt-4o again", sent(p, "gpt-4o", "openai"), "per_model_rpm")
		r7Allowed(t, "openai/gpt-4o beside it", sent(p, "openai/gpt-4o", "openai"))
		r7Refused(t, "openai/gpt-4o beside it, again", sent(p, "openai/gpt-4o", "openai"), "per_model_rpm")
	}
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
			p := modelNamePlugin(t, eachModel(1))
			ctx := context.Background()
			r7Allowed(t, "first", p.ProcessRequest(ctx, modelNameRC(tc.first, tc.firstProvider, "")))
			r7Allowed(t, "second", p.ProcessRequest(ctx, modelNameRC(tc.then, tc.thenProvider, "")))
		})
	}
}

// A request that a routing override renames only by the provider in front is one
// request of one model: it counts once.
func TestModelLimitCountsARequestOnce(t *testing.T) {
	p := modelNamePlugin(t, eachModel(2))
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

// Each of the two names can have a limit of its own. Then each holds for the
// requests that send its name, with a count apart. The one of a name alone holds
// for the other too.
func TestModelLimitSetForOneNameAndTheOther(t *testing.T) {
	bucket := func(rpm int) *tenant.RateLimitBucket { return &tenant.RateLimitBucket{RPM: rpm} }
	for _, tc := range []struct {
		name        string
		limits      map[string]*tenant.RateLimitBucket
		plain, full int // how many are served, of requests that only send this name
		both        int // how many are served, one of each name in turn
	}{
		{"plain smaller", map[string]*tenant.RateLimitBucket{"gpt-4o": bucket(1), "openai/gpt-4o": bucket(4)}, 1, 4, 5},
		{"full smaller", map[string]*tenant.RateLimitBucket{"gpt-4o": bucket(5), "openai/gpt-4o": bucket(2)}, 5, 2, 7},
		{"only the plain one, larger than the default", map[string]*tenant.RateLimitBucket{"gpt-4o": bucket(5)}, 5, 5, 5},
		{"only the full one, larger than the default", map[string]*tenant.RateLimitBucket{"openai/gpt-4o": bucket(5)}, 5, 5, 5},
	} {
		t.Run(tc.name, func(t *testing.T) {
			served := func(names ...string) (n int) {
				p := modelNamePlugin(t, &tenant.RateLimitConfig{PerModelRPM: 3, Models: tc.limits})
				for i := range 12 {
					if p.ProcessRequest(context.Background(), modelNameRC(names[i%len(names)], "openai", "")).Error == nil {
						n++
					}
				}
				return n
			}
			if plain, full, both := served("gpt-4o"), served("openai/gpt-4o"), served("gpt-4o", "openai/gpt-4o"); plain != tc.plain || full != tc.full || both != tc.both {
				t.Errorf("served plain %d, full %d, in turn %d; want %d, %d, %d", plain, full, both, tc.plain, tc.full, tc.both)
			}
		})
	}
}

// "openai/gpt-4o" is also the name of a model of OpenRouter. The two models have a
// count each, and a limit set for that name holds for the one OpenRouter lists.
func TestModelLimitKeepsAModelOfAnotherProviderApart(t *testing.T) {
	ctx := context.Background()
	type limits = map[string]*tenant.RateLimitBucket
	for _, direct := range []struct{ provider, model string }{{"openai", "gpt-4o"}, {"deepseek", "deepseek-r1"}, {"OpenAI", "gpt-4o"}} {
		full := strings.ToLower(direct.provider) + "/" + direct.model
		atOpenRouter := func() *models.RequestContext { return modelNameRC(full, "openrouter", "") }
		atDirect := func() *models.RequestContext { return modelNameRC(direct.model, direct.provider, "") }
		listing := func(_, model string) []string {
			return map[string][]string{full: {"openrouter"}, direct.model: {direct.provider}}[model]
		}
		for _, tc := range []struct {
			name       string
			rl         tenant.RateLimitConfig
			directFree bool // no limit holds for the model at the direct provider
		}{
			{"requests", *eachModel(1), false},
			{"tokens", tenant.RateLimitConfig{DefaultOutputTokens: 1, Defaults: &tenant.RateLimitDefaults{Model: &tenant.RateLimitBucket{TPM: 10}}}, false},
			{"requests at the same time", tenant.RateLimitConfig{Defaults: &tenant.RateLimitDefaults{Model: &tenant.RateLimitBucket{MaxConcurrent: 1}}}, false},
			{"a limit for the name both can mean", tenant.RateLimitConfig{Models: limits{full: {RPM: 1}}}, true},
		} {
			for _, directFirst := range []bool{false, true} {
				t.Run(fmt.Sprintf("%s/%s/direct first=%t", direct.provider, tc.name, directFirst), func(t *testing.T) {
					p := modelNamePlugin(t, &tc.rl)
					p.SetModelProviders(listing)
					first, second := atOpenRouter, atDirect
					if directFirst {
						first, second = second, first
					}
					a, b := first(), second()
					r7Allowed(t, "first", p.ProcessRequest(ctx, a))
					r7Allowed(t, "second, of the other provider", p.ProcessRequest(ctx, b))
					if p.ProcessRequest(ctx, atOpenRouter()).Error == nil {
						t.Error("openrouter again: allowed, want refused")
					}
					if free := p.ProcessRequest(ctx, atDirect()).Error == nil; free != tc.directFree {
						t.Errorf("%s again: allowed %t, want %t", direct.provider, free, tc.directFree)
					}
				})
			}
		}
	}
}

// Each kind of limit is looked up by itself: an entry that sets something else, or
// nothing, does not hide a limit saved for the other name, nor a larger one.
func TestModelLimitOfEachKindIsLookedUpByItself(t *testing.T) {
	type limits = map[string]*tenant.RateLimitBucket
	rpm, at := tenant.RateLimitBucket{RPM: 5}, tenant.RateLimitBucket{MaxConcurrent: 5}
	for _, tc := range []struct {
		name string
		rl   tenant.RateLimitConfig
	}{
		{"an empty entry", tenant.RateLimitConfig{PerModelRPM: 2, Models: limits{"gpt-4o": &rpm, "openai/gpt-4o": {}}}},
		{"a negative number", tenant.RateLimitConfig{PerModelRPM: 2, Models: limits{"gpt-4o": &rpm, "openai/gpt-4o": {RPM: -5}}}},
		{"tokens only", tenant.RateLimitConfig{PerModelRPM: 2, Models: limits{"gpt-4o": &rpm, "openai/gpt-4o": {TPM: 100000}}}},
		{"tokens only, for the plain name", tenant.RateLimitConfig{PerModelRPM: 2, Models: limits{"openai/gpt-4o": &rpm, "gpt-4o": {TPM: 100000}}}},
		{"tokens only, for a name with an ending", tenant.RateLimitConfig{PerModelRPM: 2, Models: limits{"gpt-4o": &rpm, "gpt-4o:floor": {TPM: 100000}}}},
		{"at the same time", tenant.RateLimitConfig{Defaults: &tenant.RateLimitDefaults{Model: &tenant.RateLimitBucket{MaxConcurrent: 2}}, Models: limits{"gpt-4o": &at, "openai/gpt-4o": {TPM: 100000}}}},
	} {
		for _, names := range [][]string{{"gpt-4o"}, {"openai/gpt-4o"}, {"gpt-4o", "openai/gpt-4o", "gpt-4o:floor"}} {
			t.Run(tc.name+"/"+strings.Join(names, ", "), func(t *testing.T) {
				p, served := modelNamePlugin(t, &tc.rl), 0
				for i := range 12 {
					rc := modelNameRC(names[i%len(names)], "openai", "")
					if strings.HasSuffix(rc.Model, ":floor") {
						rc.Metadata["routing_variant"] = "floor"
					}
					if p.ProcessRequest(context.Background(), rc).Error == nil {
						served++
					}
				}
				if served != 5 {
					t.Errorf("served %d, want the 5 that are saved", served)
				}
			})
		}
	}
}

// The letter case of the provider matters neither in a request nor in the name a
// limit is saved for: one count has one limit. The use is shown under that name.
func TestModelLimitSavedInAnotherLetterCase(t *testing.T) {
	bucket := func(rpm int) *tenant.RateLimitBucket { return &tenant.RateLimitBucket{RPM: rpm} }
	names := []string{"OpenAI/gpt-4o", "gpt-4o", "openai/gpt-4o"}
	for _, provider := range []string{"openai", "OpenAI"} {
		for _, set := range []map[string]*tenant.RateLimitBucket{
			{"OpenAI/gpt-4o": bucket(6)}, {"openai/gpt-4o": bucket(6)}, {"OpenAI/gpt-4o": bucket(6), "openai/gpt-4o": bucket(4)},
		} {
			t.Run(fmt.Sprintf("%s, %d saved", provider, len(set)), func(t *testing.T) {
				p := modelNamePlugin(t, &tenant.RateLimitConfig{PerModelRPM: 2, Models: set})
				for i := range 12 {
					res := p.ProcessRequest(context.Background(), modelNameRC(names[i%3], provider, ""))
					if (res.Error == nil) != (i < 6) {
						t.Fatalf("request %d, %s: %v, want 6 served", i+1, names[i%3], res.Error)
					}
				}
				snap, err := p.UsageSnapshot(context.Background(), modelNameOrg)
				if err != nil || len(snap.Models) != len(set) {
					t.Fatalf("usage = %+v (%v)", snap.Models, err)
				}
				for name, u := range snap.Models {
					if u.Usage.RPM != 6 || u.Limits.RPM != 6 {
						t.Errorf("%s: %d of %d used, want 6 of 6", name, u.Usage.RPM, u.Limits.RPM)
					}
				}
			})
		}
	}
}

// A limit saved for a name that another provider lists holds for the requests that
// send it, also for one that goes to the provider in front: they have one count.
func TestModelLimitOfANameAnotherProviderListsIsForThatName(t *testing.T) {
	ctx := context.Background()
	for _, direct := range []string{"openai", "OpenAI"} {
		for _, saved := range []string{"openai/gpt-4o", "OpenAI/gpt-4o"} {
			t.Run(fmt.Sprintf("provider %s, limit saved for %s", direct, saved), func(t *testing.T) {
				p := modelNamePlugin(t, &tenant.RateLimitConfig{PerModelRPM: 9, Models: map[string]*tenant.RateLimitBucket{saved: {RPM: 2}}})
				p.SetModelProviders(func(_, model string) []string {
					return map[string][]string{"openai/gpt-4o": {"openrouter"}, "gpt-4o": {direct}}[model]
				})
				for range 5 {
					r7Allowed(t, "gpt-4o", p.ProcessRequest(ctx, modelNameRC("gpt-4o", direct, "")))
				}
				// The name as OpenRouter lists it is the one that the limit holds there.
				if saved == "openai/gpt-4o" {
					r7Allowed(t, "at openrouter", p.ProcessRequest(ctx, modelNameRC("openai/gpt-4o", "openrouter", "")))
				} else {
					r7Allowed(t, "at "+direct, p.ProcessRequest(ctx, modelNameRC("OpenAI/gpt-4o", direct, "")))
				}
				r7Allowed(t, "at "+direct, p.ProcessRequest(ctx, modelNameRC("openai/gpt-4o", direct, "")))
				r7Refused(t, "at "+direct+" again", p.ProcessRequest(ctx, modelNameRC("OpenAI/gpt-4o", direct, "")), "per_model_rpm")
				if saved == "openai/gpt-4o" {
					r7Refused(t, "at openrouter again", p.ProcessRequest(ctx, modelNameRC("openai/gpt-4o", "openrouter", "")), "per_model_rpm")
				}
				snap, err := p.UsageSnapshot(ctx, modelNameOrg)
				if u := snap.Models[saved]; err != nil || u.Usage.RPM != 2 || u.Limits.RPM != 2 {
					t.Fatalf("usage = %+v (%v), want 2 of 2", snap.Models, err)
				}
			})
		}
	}
}

// The use of a limit is the one of the fullest count that it holds for.
func TestModelLimitUsageShowsTheCountThatRefuses(t *testing.T) {
	ctx := context.Background()
	for _, tc := range []struct{ limited, sent string }{
		{"gpt-4o", "gpt-4o"}, {"gpt-4o", "openai/gpt-4o"}, {"openai/gpt-4o", "openai/gpt-4o"}, {"openai/gpt-4o", "gpt-4o"},
	} {
		t.Run(tc.limited+" sent as "+tc.sent, func(t *testing.T) {
			p := modelNamePlugin(t, &tenant.RateLimitConfig{Models: map[string]*tenant.RateLimitBucket{tc.limited: {RPM: 2}}})
			p.SetModelProviders(func(_, model string) []string {
				return map[string][]string{"gpt-4o": {"azure", "openai"}}[model]
			})
			for range 2 {
				r7Allowed(t, tc.sent, p.ProcessRequest(ctx, modelNameRC(tc.sent, "openai", "")))
			}
			r7Refused(t, tc.sent, p.ProcessRequest(ctx, modelNameRC(tc.sent, "openai", "")), "per_model_rpm")
			snap, err := p.UsageSnapshot(ctx, modelNameOrg)
			if err != nil || snap.Models[tc.limited].Usage.RPM != 2 || len(snap.Models) != 1 {
				t.Fatalf("usage = %+v (%v), want 2 requests under %s", snap.Models, err, tc.limited)
			}
		})
	}
}

// A limit that a name has from the other one is shown with it.
func TestModelLimitUsageShowsALimitOfTheOtherName(t *testing.T) {
	ctx := context.Background()
	p := modelNamePlugin(t, &tenant.RateLimitConfig{Models: map[string]*tenant.RateLimitBucket{"gpt-4o": {RPM: 2}, "openai/gpt-4o": {TPM: 100000}}})
	p.SetModelProviders(func(_, model string) []string { return map[string][]string{"gpt-4o": {"openai"}}[model] })
	for range 2 {
		r7Allowed(t, "openai/gpt-4o", p.ProcessRequest(ctx, modelNameRC("openai/gpt-4o", "openai", "")))
	}
	r7Refused(t, "openai/gpt-4o", p.ProcessRequest(ctx, modelNameRC("openai/gpt-4o", "openai", "")), "per_model_rpm")
	snap, err := p.UsageSnapshot(ctx, modelNameOrg)
	if err != nil || len(snap.Models) != 2 {
		t.Fatalf("usage = %+v (%v)", snap.Models, err)
	}
	for name, u := range snap.Models {
		if u.Usage.RPM != 2 || u.Limits.RPM != 2 {
			t.Errorf("%s: %d of %d used, want 2 of 2", name, u.Usage.RPM, u.Limits.RPM)
		}
	}
}

// per_model_rpm alone counts each name that requests send, as in v1.68, and the model that
// a routing override puts in its place. A limit of a model set beside it counts the names
// of one model together, per_model_rpm with it.
func TestPerModelRPMAloneCountsEachName(t *testing.T) {
	ctx := context.Background()
	stamped := func(sent, now string) *models.RequestContext { // an alias of the organization
		rc := modelNameRC(now, "openai", "")
		rc.Metadata["org_rate_limit_per_model_rpm"] = `{"` + sent + `":1}`
		return rc
	}
	p := modelNamePlugin(t, &tenant.RateLimitConfig{PerModelRPM: 1})
	for name, rc := range map[string]func() *models.RequestContext{
		"gpt-4o":          func() *models.RequestContext { return modelNameRC("gpt-4o", "openai", "") },
		"openai/gpt-4o":   func() *models.RequestContext { return modelNameRC("openai/gpt-4o", "openai", "") },
		"gpt-4o:floor":    func() *models.RequestContext { return modelNameRC("gpt-4o:floor", "openai", "") },
		"our-alias":       func() *models.RequestContext { return stamped("our-alias", "gpt-4o") },
		"fast, gpt-4o-xl": func() *models.RequestContext { return modelNameRC("fast", "openai", "gpt-4o-xl") },
	} {
		r7Allowed(t, name, p.ProcessRequest(ctx, rc()))
		r7Refused(t, name+" again", p.ProcessRequest(ctx, rc()), "per_model_rpm")
	}
	r7Refused(t, "the model of a routing override, by its name", p.ProcessRequest(ctx, modelNameRC("gpt-4o-xl", "openai", "")), "per_model_rpm")

	p = modelNamePlugin(t, &tenant.RateLimitConfig{PerModelRPM: 1, Models: map[string]*tenant.RateLimitBucket{"another": {RPM: 5}}})
	r7Allowed(t, "gpt-4o", p.ProcessRequest(ctx, modelNameRC("gpt-4o", "openai", "")))
	r7Refused(t, "openai/gpt-4o beside a limit of a model", p.ProcessRequest(ctx, modelNameRC("openai/gpt-4o", "openai", "")), "per_model_rpm")
}
