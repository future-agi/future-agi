package providers

import (
	"reflect"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

// excludeTestRegistry routes "model" to u, which sends it under its own name,
// and g, which overrides it to model-prod. h is a provider that is not a
// target. The model map names mapped for "model" ("" for no entry).
func excludeTestRegistry(t *testing.T, mapped string) *Registry {
	t.Helper()
	cfg := &config.Config{
		Providers: map[string]config.ProviderConfig{
			"u": {APIFormat: "openai", BaseURL: "https://u.example", Models: []string{"u-only"}},
			"g": {APIFormat: "openai", BaseURL: "https://g.example", Models: []string{"g-only"}},
			"h": {APIFormat: "openai", BaseURL: "https://h.example", Models: []string{"h-only"}},
		},
		Routing: config.RoutingConfig{
			DefaultStrategy: "round-robin",
			Targets: map[string][]config.RoutingTargetConfig{
				"model": {{Provider: "u"}, {Provider: "g", ModelOverride: "model-prod"}},
			},
		},
	}
	if mapped != "" {
		cfg.ModelMap = map[string]string{"model": mapped}
	}
	r, err := NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { r.Close() })
	return r
}

// Registry.ExcludeTargets admits every routing target of the model, healthy or
// not and whether or not it overrides the model, and never the model map's
// provider: it only computes the set. Excluding every target is not an error.
func TestRegistryExcludeTargetsOnlyComputesTheExcludedSet(t *testing.T) {
	refusal := models.ErrForbidden("synthetic target not granted")
	for _, tc := range []struct {
		name     string
		mapped   string
		uHealthy bool
		refuse   map[string]bool
		wantSet  map[string]bool
	}{
		{name: "healthy/one-refused", mapped: "h", uHealthy: true, refuse: map[string]bool{"u": true}, wantSet: map[string]bool{"u": true}},
		{name: "unhealthy/one-refused", mapped: "h", refuse: map[string]bool{"u": true}, wantSet: map[string]bool{"u": true}},
		{name: "every-target-refused", mapped: "h", uHealthy: true, refuse: map[string]bool{"u": true, "g": true, "h": true}, wantSet: map[string]bool{"u": true, "g": true}},
		{name: "none-refused", mapped: "u", uHealthy: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r := excludeTestRegistry(t, tc.mapped)
			r.Router().SetHealthy("u", tc.uHealthy)
			var admitted []string
			set, err := r.ExcludeTargets("model", func(id string) error {
				admitted = append(admitted, id)
				if tc.refuse[id] {
					return routing.ExcludeTarget(refusal)
				}
				return nil
			})
			if err != nil {
				t.Fatalf("err = %v, want none", err)
			}
			if !reflect.DeepEqual(set, tc.wantSet) {
				t.Fatalf("excluded set = %v, want %v", set, tc.wantSet)
			}
			if want := []string{"u", "g"}; !reflect.DeepEqual(admitted, want) {
				t.Fatalf("admitted %v, want %v", admitted, want)
			}
		})
	}
}

// Registry.UnrestrictedResolution reports where ResolveForScope with nothing
// excluded would go, and agrees with it. "model" is in the model map whenever
// mapped is set, so its routing keeps to u, the target that keeps its name;
// with no entry the exact-model rule is off and g can be picked too. While u is
// healthy the pick can land on u. Once it is unhealthy the pick finds nothing
// and resolution goes to the model map's provider, under the model's own name;
// a model-map entry that names no registered provider leaves no lookup, and
// the resolution fails. The independent predicate makes an unhealthy target
// pickable again.
func TestRegistryUnrestrictedResolutionMatchesResolveForScope(t *testing.T) {
	for _, tc := range []struct {
		name        string
		mapped      string
		uHealthy    bool
		independent bool
		wantPicks   []string
		wantLookup  string
		wantServed  string // "" when ResolveForScope fails
	}{
		{name: "mapped/healthy-exact-target", mapped: "h", uHealthy: true, wantPicks: []string{"u"}, wantLookup: "h", wantServed: "u"},
		{name: "mapped/unhealthy-exact-target/lookup-a-target", mapped: "g", wantLookup: "g", wantServed: "g"},
		{name: "mapped/unhealthy-exact-target/lookup-not-a-target", mapped: "h", wantLookup: "h", wantServed: "h"},
		{name: "mapped/unhealthy-exact-target/lookup-unregistered", mapped: "missing"},
		{name: "mapped/unhealthy-but-independently-served", mapped: "h", independent: true, wantPicks: []string{"u"}, wantLookup: "h", wantServed: "u"},
		{name: "unmapped/override-pickable", uHealthy: false, wantPicks: []string{"g"}, wantServed: "g"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r := excludeTestRegistry(t, tc.mapped)
			r.Router().SetHealthy("u", tc.uHealthy)
			var independent func(string) bool
			if tc.independent {
				independent = func(id string) bool { return id == "u" }
			}
			picks, lookup := r.UnrestrictedResolution("model", independent)
			if !reflect.DeepEqual(picks, tc.wantPicks) || lookup != tc.wantLookup {
				t.Fatalf("picks %v, lookup %q; want %v, %q", picks, lookup, tc.wantPicks, tc.wantLookup)
			}
			result, err := r.ResolveForScope("model", nil, independent)
			if tc.wantServed == "" {
				if err == nil {
					t.Fatalf("resolution served %s, want a failure", result.Provider.ID())
				}
				return
			}
			if err != nil || result.Provider.ID() != tc.wantServed {
				t.Fatalf("resolution: %+v, %v; want %s", result, err, tc.wantServed)
			}
			if (len(picks) == 0) != (result.StrategyName == "") {
				t.Fatalf("resolution routed=%t, but picks %v", result.StrategyName != "", picks)
			}
		})
	}
}
