package tenant

import "testing"

// An org's revision number changes on every stored change and is never reused,
// even when the config reverts to an earlier one; a sync that changes nothing
// keeps it.
func TestStoreRevisionChangesWithEveryStoredChange(t *testing.T) {
	s := NewStore()
	if cfg, rev := s.GetWithRevision("synthetic-org"); cfg != nil || rev != 0 {
		t.Fatalf("unknown org: cfg=%v rev=%d, want nil and 0", cfg, rev)
	}

	a := &OrgConfig{Guardrails: &GuardrailConfig{PipelineMode: "sequential"}}
	b := &OrgConfig{Guardrails: &GuardrailConfig{PipelineMode: "parallel"}}
	seen := map[uint64]bool{}
	next := func(step string) uint64 {
		t.Helper()
		cfg, rev := s.GetWithRevision("synthetic-org")
		if cfg == nil || rev == 0 || seen[rev] {
			t.Fatalf("%s: cfg=%v rev=%d, want a config and a new revision", step, cfg, rev)
		}
		seen[rev] = true
		return rev
	}

	s.Set("synthetic-org", a)
	next("set")
	s.Set("synthetic-org", b)
	next("changed")
	s.Set("synthetic-org", a)
	rev := next("reverted")

	all := map[string]struct{}{"synthetic-org": {}}
	s.MergeBulk(map[string]*OrgConfig{"synthetic-org": a}, all)
	if _, got := s.GetWithRevision("synthetic-org"); got != rev {
		t.Fatalf("an unchanged sync moved the revision from %d to %d", rev, got)
	}
	s.MergeBulk(map[string]*OrgConfig{"synthetic-org": b}, all)
	next("changed by sync")

	s.LoadBulk(map[string]*OrgConfig{"synthetic-org": b})
	next("bulk load")

	s.Delete("synthetic-org")
	if cfg, got := s.GetWithRevision("synthetic-org"); cfg != nil || got != 0 {
		t.Fatalf("deleted org: cfg=%v rev=%d, want nil and 0", cfg, got)
	}
	s.Set("synthetic-org", b)
	next("set after delete")
}
