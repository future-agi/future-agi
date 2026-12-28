package agentbudget

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Without Redis, too, the budget of a run holds for a call that only names the run,
// after a first call that was served and after one that was refused.
func TestNoRedisRunIDAloneIsHeldToTheBudgetOfTheRun(t *testing.T) {
	p := testPlugin(nil, cardFee10k, nil)
	settle := func(rc *models.RequestContext) {
		rc.Billing.UpstreamMicros = 10_000
		p.ProcessResponse(bg, rc)
		rc.RunFinalizers()
	}
	for _, usd := range []float64{0.025, -1} {
		rc := inRun(call(t, 0), "served", usd)
		if apiErr := admit(p, rc, nil); apiErr != nil {
			t.Fatalf("sent %v: %v", usd, apiErr)
		}
		settle(rc)
	}
	wantExhausted(t, admit(p, inRun(call(t, 0), "served", -1), nil))
	if st := scopeState(t, p, "served"); st.SpentMicros != 20_000 || st.HeldMicros != 0 {
		t.Fatalf("run %+v, want both served calls counted", st)
	}

	wantExhausted(t, admit(p, inRun(call(t, 0), "refused", 0.005), nil))
	wantExhausted(t, admit(p, inRun(call(t, 0), "refused", -1), nil))

	// An embedding holds nothing: it is served while the run has budget left, and counts.
	for _, refused := range []bool{false, true} {
		rc := inRun(call(t, 0), "served", -1)
		rc.EndpointType, rc.Request = "embedding", nil
		apiErr := p.ProcessRequest(bg, rc).Error
		if refused {
			wantExhausted(t, apiErr)
			continue
		}
		if apiErr != nil {
			t.Fatalf("an embedding in a run with $0.005 left: %v", apiErr)
		}
		settle(rc)
	}
}

// The hold decides, not the hook: another call can set the budget between the two.
func TestNoRedisRunIDAloneIsHeldToABudgetSetAfterItsHook(t *testing.T) {
	p := testPlugin(nil, cardFee10k, nil)
	early := inRun(call(t, 0), "run", -1)
	if apiErr := p.CallCap(early, nil); apiErr != nil {
		t.Fatal(apiErr)
	}
	wantExhausted(t, admit(p, inRun(call(t, 0), "run", 0.005), nil))
	wantExhausted(t, p.ProcessRequest(bg, early).Error)
}

// A run without a budget takes no memory.
func TestNoRedisRunIDAloneMakesNoScope(t *testing.T) {
	p := testPlugin(nil, cardFee10k, nil)
	for _, endpoint := range []string{"chat", "embedding"} {
		rc := inRun(call(t, 0), "run", -1)
		rc.EndpointType = endpoint
		if apiErr := admit(p, rc, nil); apiErr != nil {
			t.Fatal(apiErr)
		}
		p.ProcessResponse(bg, rc)
		rc.RunFinalizers()
		// The reserve alone, as for a call without the hook.
		if apiErr := p.ProcessRequest(bg, inRun(call(t, 0), "run", -1)).Error; apiErr != nil {
			t.Fatal(apiErr)
		}
	}
	if n := len(p.mem.store.(*memStore).scopes); n != 0 {
		t.Fatalf("%d scopes for a run without a budget, want none", n)
	}
}
