package tenant

import (
	"reflect"
	"slices"
	"testing"
)

func TestOrgConfigCustomProviderIndex(t *testing.T) {
	t.Run("nil and empty configs", func(t *testing.T) {
		var nilCfg *OrgConfig
		if nilCfg.CustomProviderMatcher() != nil || nilCfg.CustomProviderPrefixes() != nil {
			t.Fatal("nil OrgConfig should return nil matcher and prefixes")
		}
		var nilStore *Store
		if nilStore.CustomProviderMatcher("org") != nil || nilStore.CustomProviderPrefixes("org") != nil {
			t.Fatal("nil Store should return nil matcher and prefixes")
		}
		s := NewStore()
		if err := s.Set("empty", &OrgConfig{}); err != nil {
			t.Fatal(err)
		}
		got := s.Get("empty")
		if !reflect.DeepEqual(got, &OrgConfig{}) {
			t.Fatal("Store.Set mutated OrgConfig value equality")
		}
		if s.CustomProviderMatcher("empty") != nil || len(s.CustomProviderPrefixes("empty")) != 0 {
			t.Fatal("empty config should have nil matcher and empty prefixes")
		}
	})

	t.Run("known providers only", func(t *testing.T) {
		s := NewStore()
		if err := s.Set("known", &OrgConfig{
			Providers: map[string]*ProviderConfig{
				"openai":    {Enabled: true},
				"Anthropic": {Enabled: true},
				"bedrock":   {Enabled: true},
			},
		}); err != nil {
			t.Fatal(err)
		}
		if s.CustomProviderMatcher("known") != nil {
			t.Fatal("known-only providers should produce nil custom matcher")
		}
		if prefixes := s.CustomProviderPrefixes("known"); len(prefixes) != 0 {
			t.Fatalf("known-only providers should produce no custom prefixes, got %v", prefixes)
		}
	})

	t.Run("custom providers cached in Store without mutating OrgConfig", func(t *testing.T) {
		s := NewStore()
		orig := &OrgConfig{
			Providers: map[string]*ProviderConfig{
				"openai":        {Enabled: true},
				"My-Connection": {Enabled: true},
				"custom-2":      {Enabled: true},
				"bad/name":      {Enabled: true},
			},
		}
		want := &OrgConfig{
			Providers: map[string]*ProviderConfig{
				"openai":        {Enabled: true},
				"My-Connection": {Enabled: true},
				"custom-2":      {Enabled: true},
				"bad/name":      {Enabled: true},
			},
		}
		if err := s.Set("org1", orig); err != nil {
			t.Fatal(err)
		}
		got := s.Get("org1")
		if got != orig {
			t.Fatal("Store.Set did not retain ordinary config pointer")
		}
		if !reflect.DeepEqual(got, want) {
			t.Fatal("Store.Set broke reflect.DeepEqual on OrgConfig")
		}
		m := s.CustomProviderMatcher("org1")
		if m == nil {
			t.Fatal("expected non-nil custom provider matcher")
		}
		for _, okName := range []string{"my-connection", "My-Connection", "MY-CONNECTION", "custom-2"} {
			if !m(okName) {
				t.Errorf("matcher(%q) = false, want true", okName)
			}
		}
		for _, reject := range []string{"", "openai", "meta-llama", "bad/name", "other"} {
			if m(reject) {
				t.Errorf("matcher(%q) = true, want false", reject)
			}
		}
		wantPrefixes := []string{"My-Connection", "custom-2", "my-connection"}
		if prefixes := s.CustomProviderPrefixes("org1"); !slices.Equal(prefixes, wantPrefixes) {
			t.Fatalf("prefixes = %v, want %v", prefixes, wantPrefixes)
		}
		// Re-check DeepEqual after warming cache.
		if !reflect.DeepEqual(got, want) {
			t.Fatal("CustomProviderIndex lookup mutated OrgConfig")
		}

		// LoadBulk invalidates and indexes cleanly.
		if err := s.LoadBulk(map[string]*OrgConfig{
			"org2": {Providers: map[string]*ProviderConfig{"my-router": {Enabled: true}}},
		}); err != nil {
			t.Fatal(err)
		}
		if s.CustomProviderMatcher("org1") != nil {
			t.Fatal("LoadBulk left stale org1 provider index behind")
		}
		if m2 := s.CustomProviderMatcher("org2"); m2 == nil || !m2("MY-ROUTER") {
			t.Fatal("LoadBulk did not index custom provider")
		}

		// SuspendUnbuilt invalidates the cached provider index.
		s.SuspendUnbuilt([]string{"org2"}, nil, s.Generation())
		if s.CustomProviderMatcher("org2") != nil || len(s.CustomProviderPrefixes("org2")) != 0 {
			t.Fatal("SuspendUnbuilt left stale provider index behind")
		}
	})

	t.Run("native mode and raw unstored OrgConfig both work", func(t *testing.T) {
		s, _ := boundStore(t)
		requireMutation(t, s.Set("org", &OrgConfig{
			Providers: map[string]*ProviderConfig{"my-conn": {Enabled: true}},
		}))
		if m := s.CustomProviderMatcher("org"); m == nil || !m("MY-CONN") {
			t.Fatal("native Store did not index custom provider")
		}
		requireMutation(t, s.Delete("org"))
		if s.CustomProviderMatcher("org") != nil {
			t.Fatal("native Store.Delete left stale custom provider index behind")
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
	// Warm once, matching steady-state request handling.
	_, _ = s.CustomProviderIndex("org-alloc")

	allocs := testing.AllocsPerRun(100, func() {
		m, _ := s.CustomProviderIndex("org-alloc")
		if !m("custom-conn-a") || m("meta-llama") {
			t.Fatal("unexpected matcher result")
		}
	})
	if allocs != 0 {
		t.Fatalf("hot-path custom provider lookup allocated %v times/op, want 0", allocs)
	}
}
