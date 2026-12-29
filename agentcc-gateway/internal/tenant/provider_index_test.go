package tenant

import (
	"reflect"
	"slices"
	"testing"
)

func TestOrgConfigCustomProviderIndex(t *testing.T) {
	t.Run("nil and empty configs", func(t *testing.T) {
		var nilStore *Store
		cfg, m, prefixes := nilStore.GetWithProviderIndex("org")
		if cfg != nil || m != nil || prefixes != nil {
			t.Fatal("nil Store should return nil config, matcher, and prefixes")
		}
		s := NewStore()
		if err := s.Set("empty", &OrgConfig{}); err != nil {
			t.Fatal(err)
		}
		got, m, prefixes := s.GetWithProviderIndex("empty")
		if !reflect.DeepEqual(got, &OrgConfig{}) {
			t.Fatal("Store.Set mutated OrgConfig value equality")
		}
		if m != nil || len(prefixes) != 0 {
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
		_, m, prefixes := s.GetWithProviderIndex("known")
		if m != nil {
			t.Fatal("known-only providers should produce nil custom matcher")
		}
		if len(prefixes) != 0 {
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
		got, m, prefixes := s.GetWithProviderIndex("org1")
		if got != orig {
			t.Fatal("Store.Set did not retain ordinary config pointer")
		}
		if !reflect.DeepEqual(got, want) {
			t.Fatal("Store.Set broke reflect.DeepEqual on OrgConfig")
		}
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
		if !slices.Equal(prefixes, wantPrefixes) {
			t.Fatalf("prefixes = %v, want %v", prefixes, wantPrefixes)
		}
		if !reflect.DeepEqual(got, want) {
			t.Fatal("GetWithProviderIndex lookup mutated OrgConfig")
		}

		// LoadBulk invalidates and indexes cleanly.
		if err := s.LoadBulk(map[string]*OrgConfig{
			"org2": {Providers: map[string]*ProviderConfig{"my-router": {Enabled: true}}},
		}); err != nil {
			t.Fatal(err)
		}
		if c1, m1, _ := s.GetWithProviderIndex("org1"); c1 != nil || m1 != nil {
			t.Fatal("LoadBulk left stale org1 provider index behind")
		}
		if _, m2, _ := s.GetWithProviderIndex("org2"); m2 == nil || !m2("MY-ROUTER") {
			t.Fatal("LoadBulk did not index custom provider")
		}

		// MergeFetched invalidates changed and removed org provider indexes.
		gen := s.Generation()
		if err := s.MergeFetched(
			map[string]*OrgConfig{
				"org2": {Providers: map[string]*ProviderConfig{"new-router": {Enabled: true}}},
				"org3": {Providers: map[string]*ProviderConfig{"third-conn": {Enabled: true}}},
			},
			map[string]struct{}{"org2": {}, "org3": {}},
			gen,
		); err != nil {
			t.Fatal(err)
		}
		if _, m2, p2 := s.GetWithProviderIndex("org2"); m2 == nil || m2("my-router") || !m2("NEW-ROUTER") || !slices.Equal(p2, []string{"new-router"}) {
			t.Fatalf("MergeFetched update left stale provider index for org2: prefixes=%v", p2)
		}
		if _, m3, _ := s.GetWithProviderIndex("org3"); m3 == nil || !m3("third-conn") {
			t.Fatal("MergeFetched did not index added org3 custom provider")
		}
		gen = s.Generation()
		if err := s.MergeFetched(
			map[string]*OrgConfig{},
			map[string]struct{}{"org2": {}},
			gen,
		); err != nil {
			t.Fatal(err)
		}
		if c3, m3, p3 := s.GetWithProviderIndex("org3"); c3 != nil || m3 != nil || len(p3) != 0 {
			t.Fatalf("MergeFetched removal left stale org3 provider index behind: %v", p3)
		}

		// SuspendUnbuilt invalidates the cached provider index.
		s.SuspendUnbuilt([]string{"org2"}, nil, s.Generation())
		if _, m2, p2 := s.GetWithProviderIndex("org2"); m2 != nil || len(p2) != 0 {
			t.Fatal("SuspendUnbuilt left stale provider index behind")
		}
	})

	t.Run("native mode and direct index builder both work", func(t *testing.T) {
		s, _ := boundStore(t)
		requireMutation(t, s.Set("org", &OrgConfig{
			Providers: map[string]*ProviderConfig{"my-conn": {Enabled: true}},
		}))
		if cfg, m, _ := s.GetWithProviderIndex("org"); cfg == nil || m == nil || !m("MY-CONN") {
			t.Fatal("native Store did not index custom provider")
		}
		requireMutation(t, s.Delete("org"))
		if cfg, m, _ := s.GetWithProviderIndex("org"); cfg != nil || m != nil {
			t.Fatal("native Store.Delete left stale custom provider index behind")
		}

		idx := buildOrgProviderIndex(map[string]*ProviderConfig{"direct-conn": {Enabled: true}})
		if idx.matcher == nil || !idx.matcher("DIRECT-CONN") {
			t.Fatal("buildOrgProviderIndex matcher failed")
		}
		if !slices.Equal(idx.customProviders, []string{"direct-conn"}) {
			t.Fatalf("direct prefixes = %v, want [direct-conn]", idx.customProviders)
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
	_, _, _ = s.GetWithProviderIndex("org-alloc")

	allocs := testing.AllocsPerRun(100, func() {
		cfg, m, _ := s.GetWithProviderIndex("org-alloc")
		if cfg == nil || !m("custom-conn-a") || m("meta-llama") {
			t.Fatal("unexpected matcher result")
		}
	})
	if allocs != 0 {
		t.Fatalf("hot-path custom provider lookup allocated %v times/op, want 0", allocs)
	}
}
