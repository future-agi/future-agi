package batch

import (
	"context"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
)

func TestCallerRejectionConcurrentRevokeHasNoDataRace(t *testing.T) {
	keys, k := callerTestKeys()
	p := NewProcessor(nil, WithKeyStore(keys, true))
	t.Cleanup(p.Stop)

	ctx := auth.WithBatchKeyPrincipal(context.Background(), k.ID, callerTestKeyOrg)
	wrongOrgCtx := auth.WithBatchKeyPrincipal(context.Background(), k.ID, "other-org")

	if rej := p.callerRejection(ctx); rej != "" {
		t.Fatalf("active key rejected: %q", rej)
	}
	if rej := p.callerRejection(wrongOrgCtx); rej != auth.DelegationRejection("key_revoked") {
		t.Fatalf("wrong-org key rejection = %q, want key_revoked", rej)
	}

	var wg sync.WaitGroup
	start := make(chan struct{})
	for range 8 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			<-start
			for range 200 {
				_ = p.callerRejection(ctx)
			}
		}()
	}
	wg.Add(1)
	go func() {
		defer wg.Done()
		<-start
		keys.RevokeWithIdentity(k.ID)
	}()

	close(start)
	wg.Wait()

	if rej := p.callerRejection(ctx); rej != auth.DelegationRejection("key_revoked") {
		t.Fatalf("revoked key rejection = %q, want key_revoked", rej)
	}
}
