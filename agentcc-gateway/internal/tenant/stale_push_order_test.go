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
