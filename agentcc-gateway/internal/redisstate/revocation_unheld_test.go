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
	for _, id := range []string{"cfg_1", "key_7", "key_0123456789ABCDEF01234567", "key_0123", "synthetic-unheld-any"} {
		if b.TombstoneUnheldKeyID(ctx, id) == nil {
			t.Errorf("TombstoneUnheldKeyID accepted %q", id)
		}
		if written, err := client.Redis().SIsMember(ctx, historicalIDs, id).Result(); err != nil || written {
			t.Errorf("%q was written to the ID tombstone set", id)
		}
	}
}

func TestUnheldKeyIDTombstoneFailsWithoutRedis(t *testing.T) {
	b := redisstate.NewKeyRevocationBroadcaster(nil)
	if b.TombstoneUnheldKeyID(context.Background(), "key_0123456789abcdef01234567") == nil {
		t.Error("a tombstone without Redis claimed to be written")
	}
}
