package credits

import (
	"context"
	"net/http"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// holdLife is a prepaid key with $0.10 in a store whose clock the test moves.
type holdLife struct {
	*fakeTTLKeyRedis
	cfg config.AuthConfig
	id  string
}

func newHoldLife() *holdLife {
	cfg := config.AuthConfig{Enabled: true, Keys: []config.AuthKeyConfig{
		{Name: "k1", Key: "sk-agentcc-long-call", KeyType: "managed", CreditBalance: 0.10}}}
	id := findKey(auth.NewKeyStore(cfg), "managed").ID
	return &holdLife{newFakeTTLKeyRedis(id, 100_000, time.Now()), cfg, id}
}

// gateway is one of the gateways on the store; a call may run for longest there.
func (h *holdLife) gateway(longest time.Duration) *Plugin {
	p := New(true, auth.NewKeyStore(h.cfg))
	p.SetMaxCallTime(longest)
	p.SetRedisCredit(h)
	p.SetPrices(fixedPriceLookup(models.PriceCard{Completion: 0.00002}))
	return p
}

// call holds $0.08.
func (h *holdLife) call(ctx context.Context, p *Plugin) (*models.RequestContext, int) {
	maxTokens := 4000
	rc := makeRC(h.id, "managed")
	rc.Model = "gpt-test"
	rc.Request = &models.ChatCompletionRequest{Model: "gpt-test", MaxTokens: &maxTokens}
	if res := p.ProcessRequest(ctx, rc); res.Error != nil {
		return rc, res.Error.Status
	}
	return rc, http.StatusOK
}

func (h *holdLife) after(d time.Duration) {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.now = h.now.Add(d)
}

func (h *holdLife) refuseWrites(refuse bool) {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.failWrites = refuse
}

// A prepaid key's hold lasts as long as its call may run.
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
			h := newHoldLife()
			p := h.gateway(7 * time.Minute)
			if _, status := h.call(tc.ctx, p); status != http.StatusOK {
				t.Fatalf("the first call got %d", status)
			}
			h.after(tc.end - time.Second)
			if _, status := h.call(tc.ctx, p); status != http.StatusPaymentRequired {
				t.Errorf("a second call got %d just before the first one's end, want 402: the balance is held", status)
			}
			// The gateway was killed, so nobody gave the hold back.
			h.after(time.Second + 2*budget.HoldGrace)
			if _, status := h.call(tc.ctx, p); status != http.StatusOK {
				t.Errorf("a call got %d after the hold's end, want 200", status)
			}
		})
	}
}

// A charge that the store did not take waits in the gateway that made the call. The
// hold covers it for the other gateways, also when the call was short.
func TestAShortCallsHoldCoversAChargeThatWaits(t *testing.T) {
	short, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	for name, ctx := range map[string]context.Context{
		"the call has a deadline": short,
		"no call may run longer":  context.Background(),
	} {
		t.Run(name, func(t *testing.T) {
			h := newHoldLife()
			first, second := h.gateway(10*time.Second), h.gateway(10*time.Second)
			rc, status := h.call(ctx, first)
			if status != http.StatusOK {
				t.Fatalf("the first call got %d", status)
			}
			h.refuseWrites(true)
			rc.Metadata["cost"] = "0.08"
			first.ProcessResponse(context.Background(), rc)
			h.refuseWrites(false)

			h.after(budget.MinHoldTTL - time.Second)
			if _, status := h.call(ctx, second); status != http.StatusPaymentRequired {
				t.Errorf("another gateway answered %d while the charge waits, want 402", status)
			}
			first.flushUnrecorded(h.id)
			if left, _ := h.GetBalance(h.id); left != 20_000 {
				t.Errorf("%d micro-dollars are left after the charge, want 20000", left)
			}
		})
	}
}
