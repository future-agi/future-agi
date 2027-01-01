package guardrails

import (
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// requireRevisionChanged fails unless the session's binding was ended by a
// revision change.
func requireRevisionChanged(t *testing.T, bound *RealtimePolicy, why string) {
	t.Helper()
	if err := bound.Current(); err == nil || err.Error() != "guardrail_unavailable" {
		t.Fatalf("%s: session kept running: %v", why, err)
	}
}

// Deleting an org publishes an empty snapshot into its slot and then drops
// the slot (reloadSlot, dropSlot). A session that binds no rules and is
// checked between the two finds that empty snapshot binding the same rules
// and remembers it. Once the org is recreated with a blocking check, in a new
// slot, the session's next check ends it: the remembered snapshot is never
// taken for the recreated org's.
func TestOrgReloadRealtimeSeenSnapshotOfDeletedSlotIsNotCurrent(t *testing.T) {
	f := newRebuildFactory("", "", 0)
	store := tenant.NewStore()
	store.Set("org", &tenant.OrgConfig{})
	p := NewPlugin(nil, nil, f.build, nil, store)
	rc := reloadRequest()
	defer rc.Release()
	bound, err := p.BindRealtime(rc, RealtimeTextBoth)
	if err != nil {
		t.Fatalf("bind: %+v", err)
	}
	old := p.slotFor("org")
	if old == nil || old.current.Load() == nil {
		t.Fatal("bound org has no published snapshot")
	}

	// The delete's publish, then a check, then the delete's drop.
	store.Delete("org")
	_, hash, ok := store.GetWithHash("org")
	p.snapshotMu.Lock()
	p.lastRevision++
	revision := p.lastRevision
	p.snapshotMu.Unlock()
	empty, buildErr := p.buildOrgSnapshot("org", revision, nil, hash, ok)
	if buildErr != nil {
		t.Fatal(buildErr)
	}
	old.current.Store(empty)
	if err := bound.Current(); err != nil {
		t.Fatalf("the empty snapshot ended a session that binds no rules: %v", err)
	}
	p.dropSlot("org", old, empty)
	if p.slotFor("org") != nil {
		t.Fatal("deleted org kept its slot")
	}

	store.Set("org", reloadActionConfig("2", "block"))
	if err := p.ReloadOrg("org"); err != nil {
		t.Fatal(err)
	}
	if slot := p.slotFor("org"); slot == nil || slot == old || slot.current.Load() == nil {
		t.Fatal("recreated org did not publish into a new slot")
	}
	requireRevisionChanged(t, bound, "the recreated org publishes a blocking check")
}

// With fail_open, a session bound while the first build of a blocking check
// fails is admitted without that check. When the same config later builds
// and is published, the session ends: a session bound now gets the check, so
// what the session binds from has changed though the config has not.
func TestOrgReloadRealtimeFailOpenRecoveryEndsTheSession(t *testing.T) {
	f := newRebuildFactory("", "1", 1)
	store := tenant.NewStore()
	cfg := reloadActionConfig("1", "block")
	cfg.Guardrails.FailOpen = kpBoolPtr(true)
	store.Set("org", cfg)
	p := NewPlugin(nil, nil, f.build, nil, store)
	fastRebuilds(p, 3, time.Hour)
	rc := reloadRequest()
	defer rc.Release()
	bound, err := p.BindRealtime(rc, RealtimeTextBoth)
	if err != nil {
		t.Fatalf("fail_open session refused: %+v", err)
	}
	if bound.Has(StagePre) || bound.Has(StagePost) {
		t.Fatal("the unbuilt check was bound")
	}
	if p.publishedOrgSnapshot("org") != nil {
		t.Fatal("failed first build was published")
	}
	if err := bound.Current(); err != nil {
		t.Fatalf("session ended before anything was published: %v", err)
	}

	if err := p.ReloadOrg("org"); err != nil {
		t.Fatalf("the config did not build the second time: %v", err)
	}
	requireRevisionChanged(t, bound, "the unbuilt blocking check was built and published")

	next := reloadRequest()
	defer next.Release()
	fresh, err := p.BindRealtime(next, RealtimeTextBoth)
	if err != nil {
		t.Fatalf("bind after the recovered build: %+v", err)
	}
	if gen := realtimeGen(t, fresh); gen != "1" || !fresh.Blocking(StagePre) {
		t.Fatalf("session bound after the recovered build: gen %q, blocking %v", gen, fresh.Blocking(StagePre))
	}
}

// A change that has reached the store but is not published applies to no
// request, so it does not end a session, even a change to a check the session
// binds. Publishing it does.
func TestOrgReloadRealtimeSessionSurvivesAnUnpublishedChange(t *testing.T) {
	f := newRebuildFactory("", "", 0)
	store := tenant.NewStore()
	store.Set("org", reloadActionConfig("1", "warn"))
	p := NewPlugin(nil, nil, f.build, nil, store)
	rc := reloadRequest()
	defer rc.Release()
	bound, err := p.BindRealtime(rc, RealtimeTextBoth)
	if err != nil {
		t.Fatalf("bind: %+v", err)
	}

	store.Set("org", reloadActionConfig("2", "block"))
	for range 2 {
		if err := bound.Current(); err != nil {
			t.Fatalf("an unpublished change ended the session: %v", err)
		}
	}
	p.InvalidateDynamicCache("org")
	requireRevisionChanged(t, bound, "the change was published")
}

// A published revision that binds the same rules is remembered as current;
// a later published revision that changes them still ends the session.
func TestOrgReloadRealtimeDifferingPublishAfterAnEqualOne(t *testing.T) {
	f := newRebuildFactory("", "", 0)
	store := tenant.NewStore()
	store.Set("org", reloadActionConfig("1", "warn"))
	p := NewPlugin(nil, nil, f.build, nil, store)
	rc := reloadRequest()
	defer rc.Release()
	bound, err := p.BindRealtime(rc, RealtimeTextBoth)
	if err != nil {
		t.Fatalf("bind: %+v", err)
	}

	same := reloadActionConfig("1", "warn")
	same.Providers = map[string]*tenant.ProviderConfig{"synthetic": {Enabled: true}}
	store.Set("org", same)
	p.InvalidateDynamicCache("org")
	if err := bound.Current(); err != nil {
		t.Fatalf("a revision binding the same rules ended the session: %v", err)
	}
	if published := p.publishedOrgSnapshot("org"); published == nil || published == bound.boundSnap || bound.seen.Load() != published {
		t.Fatal("the revision binding the same rules was not remembered")
	}

	store.Set("org", reloadActionConfig("2", "block"))
	p.InvalidateDynamicCache("org")
	requireRevisionChanged(t, bound, "a later revision changed a bound check")
}

// The org settings a binding reads (fail_open, timeout_ms) and each bound
// check's threshold are part of what a session binds from; the settings are
// not, for a session that binds no org check and no blocking key check.
func TestOrgReloadRealtimeDigestCoversSettingsAndThresholds(t *testing.T) {
	for _, tc := range []struct {
		name   string
		change func(cfg *tenant.OrgConfig)
	}{
		{"fail_open", func(cfg *tenant.OrgConfig) { cfg.Guardrails.FailOpen = kpBoolPtr(true) }},
		{"timeout_ms", func(cfg *tenant.OrgConfig) { cfg.Guardrails.TimeoutMs = 250 }},
		{"an org check's threshold", func(cfg *tenant.OrgConfig) {
			cfg.Guardrails.Checks["alpha"].ConfidenceThreshold = 0.5
		}},
		{"its key's blocking check's threshold", func(cfg *tenant.OrgConfig) {
			cfg.Guardrails.KeyPolicies[0].Checks["guard"].ConfidenceThreshold = 0.5
		}},
		{"its key's blocking check to redact", func(cfg *tenant.OrgConfig) {
			cfg.Guardrails.KeyPolicies[0].Checks["guard"].Action = "redact"
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := newRebuildFactory("", "", 0)
			store := tenant.NewStore()
			store.Set("org", keyScopedConfig("1", "1"))
			p := NewPlugin(nil, nil, f.build, nil, store)
			rc := keyTestContext("key-a")
			defer rc.Release()
			bound, err := p.BindRealtime(rc, RealtimeTextBoth)
			if err != nil {
				t.Fatalf("bind: %+v", err)
			}

			changed := keyScopedConfig("1", "1")
			tc.change(changed)
			store.Set("org", changed)
			p.InvalidateDynamicCache("org")
			requireRevisionChanged(t, bound, "a change to "+tc.name)
		})
	}

	t.Run("settings with nothing bound", func(t *testing.T) {
		f := newRebuildFactory("", "", 0)
		store := tenant.NewStore()
		store.Set("org", &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{}})
		p := NewPlugin(nil, nil, f.build, nil, store)
		rc := reloadRequest()
		defer rc.Release()
		bound, err := p.BindRealtime(rc, RealtimeTextBoth)
		if err != nil {
			t.Fatalf("bind: %+v", err)
		}

		store.Set("org", &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{FailOpen: kpBoolPtr(true), TimeoutMs: 250}})
		p.InvalidateDynamicCache("org")
		if err := bound.Current(); err != nil {
			t.Fatalf("settings no binding reads ended the session: %v", err)
		}
	})
}
