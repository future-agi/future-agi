package tenant

import "testing"

// orgReloadConfig is a config whose content differs by failOpen.
func orgReloadConfig(failOpen bool) *OrgConfig {
	return &OrgConfig{Guardrails: &GuardrailConfig{FailOpen: &failOpen}}
}

// A sync that brings back the config from before a bulk load is a change, for
// an org the bulk load changed and for one it dropped; an org it left as it
// was is not.
func TestOrgReloadLoadBulkThenMergeBulkIsAChange(t *testing.T) {
	syncEarlier := func(s *Store) map[string]int {
		changed := map[string]int{}
		s.SetOnChange(func(orgID string) { changed[orgID]++ })
		// The control plane still has the configs from before the bulk load.
		s.MergeBulk(
			map[string]*OrgConfig{"org-a": orgReloadConfig(false), "org-b": orgReloadConfig(false)},
			map[string]struct{}{"org-a": {}, "org-b": {}},
		)
		return changed
	}

	t.Run("org changed by the bulk load", func(t *testing.T) {
		s := NewStore()
		s.Set("org-a", orgReloadConfig(false))
		s.Set("org-b", orgReloadConfig(false))
		s.LoadBulk(map[string]*OrgConfig{"org-a": orgReloadConfig(true), "org-b": orgReloadConfig(false)})

		changed := syncEarlier(s)
		if changed["org-a"] != 1 {
			t.Fatalf("sync back to the earlier config fired onChange %d times for org-a, want 1", changed["org-a"])
		}
		if changed["org-b"] != 0 {
			t.Fatalf("sync of an unchanged config fired onChange %d times for org-b", changed["org-b"])
		}
		if got := s.Get("org-a"); got == nil || got.Guardrails.FailOpen == nil || *got.Guardrails.FailOpen {
			t.Fatal("store does not hold the synced config")
		}
	})

	t.Run("org dropped by the bulk load", func(t *testing.T) {
		s := NewStore()
		s.Set("org-a", orgReloadConfig(false))
		s.Set("org-b", orgReloadConfig(false))
		s.LoadBulk(map[string]*OrgConfig{"org-b": orgReloadConfig(false)})
		if _, _, ok := s.GetWithHash("org-a"); ok {
			t.Fatal("bulk load kept the dropped org")
		}

		changed := syncEarlier(s)
		if changed["org-a"] != 1 {
			t.Fatalf("sync restoring a dropped org fired onChange %d times, want 1", changed["org-a"])
		}
		if changed["org-b"] != 0 {
			t.Fatalf("sync of an unchanged config fired onChange %d times for org-b", changed["org-b"])
		}
	})
}

// LoadBulk reports exactly the orgs it removed, including one written just
// before the load, and none it kept.
func TestOrgReloadLoadBulkReturnsRemovedOrgs(t *testing.T) {
	s := NewStore()
	s.Set("org-a", orgReloadConfig(false))
	s.Set("org-b", orgReloadConfig(false))
	s.Set("org-late", orgReloadConfig(true)) // written after the caller last listed the store
	if err := s.LoadBulk(map[string]*OrgConfig{"org-b": orgReloadConfig(true), "org-new": orgReloadConfig(false)}); err != nil {
		t.Fatalf("LoadBulk failed: %v", err)
	}
	if _, _, ok := s.GetWithHash("org-a"); ok {
		t.Fatal("bulk load kept removed org-a")
	}
	if _, _, ok := s.GetWithHash("org-late"); ok {
		t.Fatal("bulk load kept removed org-late")
	}
	if err := s.LoadBulk(map[string]*OrgConfig{"org-b": orgReloadConfig(true), "org-new": orgReloadConfig(false)}); err != nil {
		t.Fatalf("second LoadBulk failed: %v", err)
	}
}

// GetWithHash returns a hash that follows the config's content: an equal copy
// keeps it, new content changes it, and a deleted org has none.
func TestOrgReloadGetWithHashFollowsContent(t *testing.T) {
	s := NewStore()
	if cfg, _, ok := s.GetWithHash("org"); cfg != nil || ok {
		t.Fatal("unknown org reported a config")
	}

	s.Set("org", orgReloadConfig(false))
	_, first, ok := s.GetWithHash("org")
	if !ok {
		t.Fatal("stored org reported no config")
	}

	equal := orgReloadConfig(false)
	s.MergeBulk(map[string]*OrgConfig{"org": equal}, map[string]struct{}{"org": {}})
	cfg, same, _ := s.GetWithHash("org")
	if cfg != equal {
		t.Fatal("GetWithHash did not return the stored config")
	}
	if same != first {
		t.Fatal("an equal copy changed the hash")
	}

	s.Set("org", orgReloadConfig(true))
	if _, next, _ := s.GetWithHash("org"); next == first {
		t.Fatal("new content kept the old hash")
	}

	s.Delete("org")
	if cfg, _, ok := s.GetWithHash("org"); cfg != nil || ok {
		t.Fatal("deleted org still reports a config")
	}
}
