package guardrails

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A stand-in plugin receives no config changes and publishes nothing after
// the bind, so its sessions compare against the store: a change outside what
// a session binds leaves it running, and a check added to the store ends it
// with no change callback at all.
func TestOrgReloadRealtimeStandInFollowsTheStore(t *testing.T) {
	store := tenant.NewStore()
	store.Set("org", &tenant.OrgConfig{})
	p := NewStandInPlugin(nil, nil, store)
	rc := reloadRequest()
	defer rc.Release()
	bound, err := p.BindRealtime(rc, RealtimeTextBoth)
	if err != nil {
		t.Fatalf("bind: %+v", err)
	}
	if bound.Has(StagePre) || bound.Has(StagePost) || bound.Current() != nil {
		t.Fatal("empty binding not current")
	}

	store.Set("org", &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{"synthetic": {Enabled: true}}})
	for range 2 {
		if err := bound.Current(); err != nil {
			t.Fatalf("a provider change ended the session: %v", err)
		}
	}

	store.Set("org", reloadActionConfig("2", "block"))
	requireRevisionChanged(t, bound, "a blocking check was added to the store")
}
