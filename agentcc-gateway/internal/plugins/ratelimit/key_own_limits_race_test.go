package ratelimit

import (
	"context"
	"strconv"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A key's limit is changed while the key is in use. Under -race this is the test that
// both sides take the store's lock. Afterwards the last limit holds.
func TestALimitIsChangedBesideCallsOfTheKey(t *testing.T) {
	keys := auth.NewKeyStore(config.AuthConfig{Enabled: true})
	key, _ := keys.Create("app", "", nil, nil, map[string]string{
		"org_id": "o", "user_id": "u", "rate_limit_rpm": "1000000", "rate_limit_tpm": "1000000",
		"rate_limits_enforced": "rate_limit_rpm,rate_limit_tpm",
	})
	p := New(config.RateLimitConfig{Enabled: true}, keys, nil)
	defer p.Stop()
	change := func(limit int) {
		n := strconv.Itoa(limit)
		if _, err := keys.Update(key.ID, nil, nil, nil, nil, map[string]string{"rate_limit_rpm": n, "rate_limit_tpm": n}); err != nil {
			t.Error(err)
		}
	}
	call := func() bool {
		rc := &models.RequestContext{Metadata: map[string]string{"auth_key_id": key.ID}, Request: &models.ChatCompletionRequest{Model: "m"}}
		defer p.ProcessResponse(context.Background(), rc)
		return p.ProcessRequest(context.Background(), rc).Error == nil
	}
	const times = 500
	var both sync.WaitGroup
	both.Add(2)
	go func() {
		defer both.Done()
		for i := range times {
			change(1_000_000 + i)
		}
	}()
	go func() {
		defer both.Done()
		for range times {
			if !call() {
				t.Error("a call was refused below every one of the limits")
				return
			}
		}
	}()
	both.Wait()
	change(times)
	if call() {
		t.Errorf("a call was served, though the limit is %d and as many were", times)
	}
}
