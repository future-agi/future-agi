package credits

import (
	"context"
	"net/http"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

func fixedPriceLookup(card models.PriceCard) models.PriceLookup {
	return func(_, _, _ string) (models.PriceCard, bool) {
		return card, true
	}
}

func TestP0_2_ManagedKey100ConcurrentBurstNeverOverdrafts(t *testing.T) {
	// Managed key starts with $0.10 (100,000 micros).
	// Each request holds $0.02 (20,000 micros) worst-case (1000 out tokens @ $20/1M = $0.02).
	cfg := config.AuthConfig{
		Enabled: true,
		Keys: []config.AuthKeyConfig{
			{
				Name:          "burst-managed",
				Key:           "sk-agentcc-burst-managed",
				KeyType:       "managed",
				CreditBalance: 0.10,
			},
		},
	}
	ks := auth.NewKeyStore(cfg)
	managed := findKey(ks, "managed")
	if managed == nil {
		t.Fatal("managed key missing")
	}

	p := New(true, ks)
	p.SetPrices(fixedPriceLookup(models.PriceCard{
		Prompt:     0.0,
		Completion: 0.00002, // $20 per 1M completion tokens -> 1000 tokens = $0.02 (20,000 micros)
	}))

	const burst = 100
	start := make(chan struct{})
	var admitted atomic.Int64
	var rejected atomic.Int64
	var wg sync.WaitGroup

	for i := 0; i < burst; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			rc := makeRC(managed.ID, "managed")
			defer rc.Release()
			defer rc.RunFinalizers()
			maxTok := 1000
			rc.Model = "gpt-test"
			rc.Provider = "openai"
			rc.Request = &models.ChatCompletionRequest{
				Model:     "gpt-test",
				MaxTokens: &maxTok,
			}

			<-start
			res := p.ProcessRequest(context.Background(), rc)
			if res.Action != pipeline.Continue {
				if res.Error == nil || res.Error.Status != http.StatusPaymentRequired {
					t.Errorf("expected 402 payment_required, got %+v", res.Error)
				}
				rejected.Add(1)
				return
			}
			admitted.Add(1)
			// Simulate upstream execution latency so all concurrent callers overlap in flight.
			time.Sleep(10 * time.Millisecond)
			rc.Metadata["cost"] = "0.020000"
			p.ProcessResponse(context.Background(), rc)
		}()
	}

	close(start)
	wg.Wait()

	if admitted.Load() != 5 {
		t.Fatalf("P0-2 overdraft: expected exactly 5 admitted out of %d ($0.10 / $0.02), got %d (rejected=%d)",
			burst, admitted.Load(), rejected.Load())
	}
	if rejected.Load() != burst-5 {
		t.Fatalf("expected %d rejected, got %d", burst-5, rejected.Load())
	}
	if bal := managed.BalanceMicros(); bal < 0 {
		t.Fatalf("P0-2 overdraft: managed key balance went negative: %d micros ($%.6f)", bal, auth.MicrosToUSD(bal))
	} else if bal != 0 {
		t.Fatalf("expected exact 0 balance after 5 x $0.02 on $0.10, got %d micros", bal)
	}
}

func TestP0_2_ManagedKeyCancelledHoldReleasedByFinalizer(t *testing.T) {
	cfg := config.AuthConfig{
		Enabled: true,
		Keys: []config.AuthKeyConfig{
			{Name: "cancel-key", Key: "sk-agentcc-cancel", KeyType: "managed", CreditBalance: 0.02},
		},
	}
	ks := auth.NewKeyStore(cfg)
	managed := findKey(ks, "managed")
	p := New(true, ks)
	p.SetPrices(fixedPriceLookup(models.PriceCard{Completion: 0.00002}))

	maxTok := 1000
	rc1 := makeRC(managed.ID, "managed")
	rc1.Model = "gpt-test"
	rc1.Request = &models.ChatCompletionRequest{Model: "gpt-test", MaxTokens: &maxTok}
	if res := p.ProcessRequest(context.Background(), rc1); res.Action != pipeline.Continue {
		t.Fatalf("first request should be admitted, got %+v", res.Error)
	}

	// Second concurrent request must be refused while rc1 holds the full $0.02.
	rc2 := makeRC(managed.ID, "managed")
	rc2.Model = "gpt-test"
	rc2.Request = &models.ChatCompletionRequest{Model: "gpt-test", MaxTokens: &maxTok}
	if res := p.ProcessRequest(context.Background(), rc2); res.Action == pipeline.Continue {
		t.Fatal("second concurrent request should be blocked while rc1 holds balance")
	}
	rc2.RunFinalizers()
	rc2.Release()

	// rc1 aborts/cancels without calling ProcessResponse -> finalizer releases the hold.
	rc1.RunFinalizers()
	rc1.Release()

	// Third request must now succeed because the cancelled hold was released.
	rc3 := makeRC(managed.ID, "managed")
	defer rc3.Release()
	defer rc3.RunFinalizers()
	rc3.Model = "gpt-test"
	rc3.Request = &models.ChatCompletionRequest{Model: "gpt-test", MaxTokens: &maxTok}
	if res := p.ProcessRequest(context.Background(), rc3); res.Action != pipeline.Continue {
		t.Fatalf("request after cancelled hold release failed: %+v", res.Error)
	}
}

type raceFlushRedisCredit struct {
	mu          sync.Mutex
	balance     int64
	full        bool
	deductCalls atomic.Int64
	totalDeduct atomic.Int64
}

func (f *raceFlushRedisCredit) DeductMicros(_ string, amount int64) (int64, bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.full {
		return 0, false
	}
	f.deductCalls.Add(1)
	f.totalDeduct.Add(amount)
	f.balance -= amount
	return f.balance, true
}
func (f *raceFlushRedisCredit) ForceDeductMicros(id string, amount int64) (int64, bool) {
	return f.DeductMicros(id, amount)
}
func (f *raceFlushRedisCredit) GetBalance(string) (int64, bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.balance, true
}
func (f *raceFlushRedisCredit) Available() bool { return true }

func TestP0_2_FlushUnrecorded100ConcurrentNoDoubleDeduct(t *testing.T) {
	ks := newKeyStore()
	managed := findKey(ks, "managed")
	p := New(true, ks)
	store := &raceFlushRedisCredit{balance: 5_000_000, full: true}
	p.SetRedisCredit(store)

	// Record $1.20 of unrecorded charges while Redis refuses writes.
	p.addUnrecorded(managed.ID, 1_200_000)

	// Redis recovers; fire 100 concurrent flushUnrecorded calls under -race.
	store.mu.Lock()
	store.full = false
	store.mu.Unlock()

	start := make(chan struct{})
	var wg sync.WaitGroup
	for i := 0; i < 100; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			<-start
			p.flushUnrecorded(managed.ID)
		}()
	}
	close(start)
	wg.Wait()

	if got := store.totalDeduct.Load(); got != 1_200_000 {
		t.Fatalf("P0-2 double-deduct race: Redis deducted %d micros (calls=%d), want exactly 1200000",
			got, store.deductCalls.Load())
	}
	if rem := p.unrecordedMicros(managed.ID); rem != 0 {
		t.Fatalf("expected 0 unrecorded remaining, got %d", rem)
	}
}
