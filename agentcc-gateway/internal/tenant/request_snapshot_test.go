package tenant

import (
	"context"
	"testing"
)

func TestConfigSnapshotOnlyResolvesAddressedOrg(t *testing.T) {
	live := NewStore()
	pinned, refreshed := &OrgConfig{}, &OrgConfig{}
	ctx := WithConfigSnapshot(context.Background(), "one", pinned)
	live.Set("one", refreshed)
	live.Set("two", refreshed)

	view := live.ForRequest(ctx)
	if view.Get("one") != pinned || view.Get("two") != nil {
		t.Fatal("snapshot must resolve only its authenticated org and exact config")
	}
	if live.ForRequest(context.Background()).Get("one") != refreshed {
		t.Fatal("ordinary requests should still see the live config")
	}
	if live.ForRequest(WithConfigSnapshot(ctx, "one", nil)).Get("one") != nil {
		t.Fatal("a pinned missing config must not fall through to the live store")
	}
}
