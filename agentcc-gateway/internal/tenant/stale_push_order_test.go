package tenant

import "testing"

func boolPtr(v bool) *bool { return &v }

func TestStoreSetRefusesStaleVersionedConfigPush(t *testing.T) {
	store := NewStore()

	newer := &OrgConfig{
		Meta: &ConfigMeta{
			Version:  2,
			PushedAt: "2026-12-15T02:05:00Z",
		},
		Guardrails: &GuardrailConfig{FailOpen: boolPtr(false)},
	}
	older := &OrgConfig{
		Meta: &ConfigMeta{
			Version:  1,
			PushedAt: "2026-12-15T02:04:00Z",
		},
		Guardrails: &GuardrailConfig{FailOpen: boolPtr(true)},
	}

	if err := store.Set("org-1", newer); err != nil {
		t.Fatalf("set newer: %v", err)
	}
	if err := store.Set("org-1", older); err != nil {
		t.Fatalf("set older: %v", err)
	}

	got := store.Get("org-1")
	if got == nil || got.Meta == nil || got.Meta.Version != 2 {
		t.Fatalf("expected version 2 to be retained, got %+v", got)
	}
	if got.Guardrails == nil || got.Guardrails.FailOpen == nil || *got.Guardrails.FailOpen {
		t.Fatalf("expected fail-closed config to be retained, got %+v", got.Guardrails)
	}
}

func TestStoreSetRefusesOlderTimestampOnSameVersion(t *testing.T) {
	store := NewStore()

	newer := &OrgConfig{
		Meta: &ConfigMeta{
			Version:  3,
			PushedAt: "2026-12-15T02:10:00Z",
		},
		Guardrails: &GuardrailConfig{FailOpen: boolPtr(false)},
	}
	delayedSameVersion := &OrgConfig{
		Meta: &ConfigMeta{
			Version:  3,
			PushedAt: "2026-12-15T02:09:30Z",
		},
		Guardrails: &GuardrailConfig{FailOpen: boolPtr(true)},
	}

	if err := store.Set("org-2", newer); err != nil {
		t.Fatalf("set newer: %v", err)
	}
	if err := store.Set("org-2", delayedSameVersion); err != nil {
		t.Fatalf("set delayed same version: %v", err)
	}

	got := store.Get("org-2")
	if got == nil || got.Guardrails == nil || got.Guardrails.FailOpen == nil || *got.Guardrails.FailOpen {
		t.Fatalf("expected newer timestamp config to stay active, got %+v", got)
	}
}

func TestStoreSetAcceptsMixedVersionUnversionedPush(t *testing.T) {
	store := NewStore()

	versionedCfg := &OrgConfig{
		Meta: &ConfigMeta{Version: 5, PushedAt: "2026-12-15T02:00:00Z"},
	}
	legacyUnversioned := &OrgConfig{
		Guardrails: &GuardrailConfig{FailOpen: boolPtr(true)},
	}

	if err := store.Set("org-3", versionedCfg); err != nil {
		t.Fatalf("set versioned: %v", err)
	}
	if err := store.Set("org-3", legacyUnversioned); err != nil {
		t.Fatalf("set legacy unversioned: %v", err)
	}

	got := store.Get("org-3")
	if got == nil || got.Guardrails == nil || got.Guardrails.FailOpen == nil || !*got.Guardrails.FailOpen {
		t.Fatalf("expected mixed-version unversioned push to be accepted, got %+v", got)
	}
}

// PushedAt orders two pushes; the version decides only when it cannot.
func TestStoreSetKeepsTheLastSavedOrActivatedConfig(t *testing.T) {
	const early, late = "2026-12-15T02:04:00Z", "2026-12-15T02:05:00.5Z"
	stores := map[string]func(t *testing.T) *Store{
		"plain store": func(*testing.T) *Store { return NewStore() },
		"store with a native runtime": func(t *testing.T) *Store {
			store, _ := boundStore(t)
			return store
		},
	}
	for storeName, newStore := range stores {
		for _, tc := range []struct {
			name         string
			held, pushed ConfigMeta
			wantReplaced bool
		}{
			{"rollback to a lower version", ConfigMeta{Version: 5, PushedAt: early}, ConfigMeta{Version: 4, PushedAt: late}, true},
			{"slow push of the version that was rolled back", ConfigMeta{Version: 4, PushedAt: late}, ConfigMeta{Version: 5, PushedAt: early}, false},
			{"new save after a rollback", ConfigMeta{Version: 4, PushedAt: early}, ConfigMeta{Version: 6, PushedAt: late}, true},
			{"slow push of the version before a save", ConfigMeta{Version: 5, PushedAt: late}, ConfigMeta{Version: 4, PushedAt: early}, false},
			{"same time in another zone, higher version", ConfigMeta{Version: 4, PushedAt: early}, ConfigMeta{Version: 5, PushedAt: "2026-12-15T07:34:00+05:30"}, true},
			{"same time, lower version", ConfigMeta{Version: 5, PushedAt: early}, ConfigMeta{Version: 4, PushedAt: early}, false},
			// A provider key change pushes the active version again.
			{"same version and time", ConfigMeta{Version: 5, PushedAt: early}, ConfigMeta{Version: 5, PushedAt: early}, true},
			{"held time missing, lower version", ConfigMeta{Version: 5}, ConfigMeta{Version: 4, PushedAt: late}, false},
			{"held time missing, higher version", ConfigMeta{Version: 4}, ConfigMeta{Version: 5, PushedAt: early}, true},
			{"pushed time unreadable, lower version", ConfigMeta{Version: 5, PushedAt: early}, ConfigMeta{Version: 4, PushedAt: "yesterday"}, false},
			{"pushed time unreadable, higher version", ConfigMeta{Version: 4, PushedAt: late}, ConfigMeta{Version: 5, PushedAt: "yesterday"}, true},
		} {
			t.Run(storeName+"/"+tc.name, func(t *testing.T) {
				store := newStore(t)
				held, pushed := tc.held, tc.pushed
				held.ConfigID, pushed.ConfigID = "held", "pushed"
				for _, meta := range []*ConfigMeta{&held, &pushed} {
					if err := store.Set("org-1", &OrgConfig{Meta: meta}); err != nil {
						t.Fatalf("set %s config: %v", meta.ConfigID, err)
					}
				}
				want := "held"
				if tc.wantReplaced {
					want = "pushed"
				}
				if got := store.Get("org-1").Meta.ConfigID; got != want {
					t.Fatalf("active config = %s, want %s", got, want)
				}
			})
		}
	}
}
