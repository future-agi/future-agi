package tenant

import (
	"slices"
	"testing"
)

func TestOrgConfigCustomProviderIndex(t *testing.T) {
	t.Run("nil and known-only configs return nil matcher and prefixes", func(t *testing.T) {
		var nilCfg *OrgConfig
		if nilCfg.CustomProviderMatcher() != nil || nilCfg.CustomProviderPrefixes() != nil {
			t.Fatal("nil OrgConfig returned non-nil provider index")
		}

		s := NewStore()
		if err := s.Set("known", &OrgConfig{
			Providers: map[string]*ProviderConfig{
				"openai":     {Enabled: true},
				"OpenAI":     {Enabled: true},
				"openrouter": {Enabled: true},
			},
		}); err != nil {
			t.Fatal(err)
		}
		cfg := s.Get("known")
		if cfg.CustomProviderMatcher() != nil {
			t.Fatal("known-only org returned non-nil custom matcher")
		}
		if prefixes := cfg.CustomProviderPrefixes(); len(prefixes) != 0 {
			t.Fatalf("known-only org prefixes = %v, want empty", prefixes)
		}
	})

	t.Run("store lifecycle populates and clears precomputed index", func(t *testing.T) {
		s := NewStore()
		cfg := &OrgConfig{
			Providers: map[string]*ProviderConfig{
				"openai":        {Enabled: true},
				"My-Connection": {Enabled: true},
				"custom-2":      {Enabled: true},
				"":              {Enabled: true},
				"bad/name":      {Enabled: true},
			},
		}
		if err := s.Set("org1", cfg); err != nil {
			t.Fatal(err)
		}
		got := s.Get("org1")
		if got != cfg {
			t.Fatal("Store.Set did not retain ordinary config pointer")
		}
		m := got.CustomProviderMatcher()
		if m == nil {
			t.Fatal("expected non-nil custom provider matcher")
		}
		for _, want := range []string{"my-connection", "My-Connection", "MY-CONNECTION", "custom-2"} {
			if !m(want) {
				t.Errorf("matcher(%q) = false, want true", want)
			}
		}
		for _, reject := range []string{"", "openai", "meta-llama", "bad/name", "other"} {
			if m(reject) {
				t.Errorf("matcher(%q) = true, want false", reject)
			}
		}
		wantPrefixes := []string{"My-Connection", "custom-2", "my-connection"}
		if prefixes := got.CustomProviderPrefixes(); !slices.Equal(prefixes, wantPrefixes) {
			t.Fatalf("prefixes = %v, want %v", prefixes, wantPrefixes)
		}

		// LoadBulk and MergeFetched populate the index too.
		if err := s.LoadBulk(map[string]*OrgConfig{
			"org2": {Providers: map[string]*ProviderConfig{"my-router": {Enabled: true}}},
		}); err != nil {
			t.Fatal(err)
		}
		if m2 := s.Get("org2").CustomProviderMatcher(); m2 == nil || !m2("MY-ROUTER") {
			t.Fatal("LoadBulk did not index custom provider")
		}

		// SuspendUnbuilt clears Providers and the cached provider index.
		s.SuspendUnbuilt([]string{"org2"}, nil, s.Generation())
		if s.Get("org2").CustomProviderMatcher() != nil || len(s.Get("org2").CustomProviderPrefixes()) != 0 {
			t.Fatal("SuspendUnbuilt left stale provider index behind")
		}
	})

	t.Run("native mode and raw unstored OrgConfig both work", func(t *testing.T) {
		s, _ := boundStore(t)
		requireMutation(t, s.Set("org", &OrgConfig{
			Providers: map[string]*ProviderConfig{"my-conn": {Enabled: true}},
		}))
		got := s.Get("org")
		if m := got.CustomProviderMatcher(); m == nil || !m("MY-CONN") {
			t.Fatal("native Store.Get did not populate custom provider index")
		}

		raw := &OrgConfig{Providers: map[string]*ProviderConfig{"direct-conn": {Enabled: true}}}
		if m := raw.CustomProviderMatcher(); m == nil || !m("DIRECT-CONN") {
			t.Fatal("raw OrgConfig fallback matcher failed")
		}
		if !slices.Equal(raw.CustomProviderPrefixes(), []string{"direct-conn"}) {
			t.Fatalf("raw prefixes = %v, want [direct-conn]", raw.CustomProviderPrefixes())
		}
	})
}

func TestOrgConfigCustomProviderLookupZeroAllocs(t *testing.T) {
	s := NewStore()
	provs := make(map[string]*ProviderConfig, 20)
	for i := 0; i < 20; i++ {
		provs["custom-conn-"+string(rune('a'+i))] = &ProviderConfig{Enabled: true}
	}
	if err := s.Set("org-alloc", &OrgConfig{Providers: provs}); err != nil {
		t.Fatal(err)
	}
	cfg := s.Get("org-alloc")

	allocs := testing.AllocsPerRun(100, func() {
		m := cfg.CustomProviderMatcher()
		_ = cfg.CustomProviderPrefixes()
		if !m("custom-conn-a") || m("meta-llama") {
			t.Fatal("unexpected matcher result")
		}
	})
	if allocs != 0 {
		t.Fatalf("hot-path custom provider lookup allocated %v times/op, want 0", allocs)
	}
}
