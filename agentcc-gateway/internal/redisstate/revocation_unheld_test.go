package redisstate_test

import (
	"context"
	"fmt"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

func TestUnheldKeyIDTombstoneRefusesTheKeyOnAReplicaThatStillHoldsIt(t *testing.T) {
	client := historicalClient(t)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	suffix := fmt.Sprintf("%024x", time.Now().UnixNano())[:24]
	id, raw, clean := "key_"+suffix, "synthetic-unheld-"+suffix, "synthetic-unheld-clean-"+suffix
	t.Cleanup(func() { _ = client.Redis().SRem(context.Background(), historicalIDs, id).Err() })

	b := redisstate.NewKeyRevocationBroadcaster(client)
	// Another replica still holds the key; the replica that answered the DELETE
	// does not, so only the ID can be recorded.
	other := historicalStore(t, id, raw, clean)
	bindHistoricalAuthority(t, other, b)
	if other.Authenticate(raw) == nil {
		t.Fatal("positive control denied before the tombstone")
	}

	if err := b.TombstoneUnheldKeyID(ctx, id); err != nil {
		t.Fatal("tombstone for a minted key ID was not written")
	}

	if written, err := client.Redis().SIsMember(ctx, historicalIDs, id).Result(); err != nil || !written {
		t.Error("the ID tombstone is not in the set every replica reads")
	}
	assertHistoricalDenied(t, other, raw)
	if other.Authenticate(clean) == nil {
		t.Error("an unrelated key was refused after the tombstone")
	}
}

func TestUnheldKeyIDTombstoneNeverWritesSlotOrConfigIDs(t *testing.T) {
	client := historicalClient(t)
	ctx := context.Background()
	b := redisstate.NewKeyRevocationBroadcaster(client)
	for _, id := range []string{
		"cfg_1",
		"key_7",
		"key_0123456789ABCDEF01234567",
		"key_0123",
		"harness_authoring_1",
		"harness_authoring_test",
		"harness_authoring_03EA819C-3391-46AC-AA0C-724AAC713E8F",
		"harness_authoring_03ea819c-3391-46ac-aa0c-724aac713e8",
		"synthetic-unheld-any",
	} {
		if b.TombstoneUnheldKeyID(ctx, id) == nil {
			t.Errorf("TombstoneUnheldKeyID accepted %q", id)
		}
		if written, err := client.Redis().SIsMember(ctx, historicalIDs, id).Result(); err != nil || written {
			t.Errorf("%q was written to the ID tombstone set", id)
		}
	}
}

func TestUnheldAuthoringKeyIDTombstoneRefusesTheKeyOnAReplicaThatStillHoldsIt(t *testing.T) {
	client := historicalClient(t)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	suffix := fmt.Sprintf("%012x", time.Now().UnixNano())[:12]
	id := "harness_authoring_03ea819c-3391-46ac-aa0c-" + suffix
	raw, clean := "sk-harness-unheld-"+suffix, "sk-harness-clean-"+suffix
	t.Cleanup(func() { _ = client.Redis().SRem(context.Background(), historicalIDs, id).Err() })

	b := redisstate.NewKeyRevocationBroadcaster(client)
	other := historicalStore(t, id, raw, clean)
	bindHistoricalAuthority(t, other, b)
	if other.Authenticate(raw) == nil {
		t.Fatal("positive control denied before the tombstone")
	}

	if err := b.TombstoneUnheldKeyID(ctx, id); err != nil {
		t.Fatalf("tombstone for an authoring key ID was not written: %v", err)
	}

	if written, err := client.Redis().SIsMember(ctx, historicalIDs, id).Result(); err != nil || !written {
		t.Error("the authoring key ID tombstone is not in the set every replica reads")
	}
	assertHistoricalDenied(t, other, raw)
	if other.Authenticate(clean) == nil {
		t.Error("an unrelated key was refused after the authoring key tombstone")
	}
}

func TestUnheldKeyIDTombstoneFailsWithoutRedis(t *testing.T) {
	b := redisstate.NewKeyRevocationBroadcaster(nil)
	for _, id := range []string{
		"key_0123456789abcdef01234567",
		"harness_authoring_03ea819c-3391-46ac-aa0c-724aac713e8f",
	} {
		if b.TombstoneUnheldKeyID(context.Background(), id) == nil {
			t.Errorf("a tombstone without Redis claimed to be written for %q", id)
		}
	}
}
