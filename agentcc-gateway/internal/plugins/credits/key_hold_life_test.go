package credits

import (
	"context"
	"net/http"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A prepaid key's hold lasts as long as its call may run. Without it another call
// can spend the same balance while the first one still runs.
func TestAKeysHoldOutlivesItsCall(t *testing.T) {
	long, cancel := context.WithTimeout(context.Background(), 20*time.Minute)
	defer cancel()
	for name, tc := range map[string]struct {
		ctx context.Context
		end time.Duration
	}{
		"the call has a deadline":  {long, 20 * time.Minute},
		"the longest call allowed": {context.Background(), 7 * time.Minute},
	} {
		t.Run(name, func(t *testing.T) {
			keys := auth.NewKeyStore(config.AuthConfig{Enabled: true, Keys: []config.AuthKeyConfig{
				{Name: "k1", Key: "sk-agentcc-long-call", KeyType: "managed", CreditBalance: 0.10}}})
			key := findKey(keys, "managed")
			store := newFakeTTLKeyRedis(key.ID, 100_000, time.Now())
			p := New(true, keys)
			p.SetMaxCallTime(7 * time.Minute)
			p.SetRedisCredit(store)
			p.SetPrices(fixedPriceLookup(models.PriceCard{Completion: 0.00002}))
			call := func() int {
				maxTokens := 4000 // $0.08 of the $0.10
				rc := makeRC(key.ID, "managed")
				rc.Model = "gpt-test"
				rc.Request = &models.ChatCompletionRequest{Model: "gpt-test", MaxTokens: &maxTokens}
				if res := p.ProcessRequest(tc.ctx, rc); res.Error != nil {
					return res.Error.Status
				}
				return http.StatusOK
			}
			after := func(d time.Duration) {
				store.mu.Lock()
				defer store.mu.Unlock()
				store.now = store.now.Add(d)
			}
			if status := call(); status != http.StatusOK {
				t.Fatalf("the first call got %d", status)
			}
			after(tc.end - time.Second)
			if status := call(); status != http.StatusPaymentRequired {
				t.Errorf("a second call got %d just before the first one's end, want 402: the balance is held", status)
			}
			// The gateway was killed, so nobody gave the hold back.
			after(time.Second + 2*keyHoldGrace)
			if status := call(); status != http.StatusOK {
				t.Errorf("a call got %d after the hold's end, want 200", status)
			}
		})
	}
}
