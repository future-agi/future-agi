package agentbudget

import (
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Two calls in flight leave a run too little for a third. The refusal names the
// price for long prompts only when something is left. It is the same when the
// two take their part after the third call read what is left.
func TestRunBudgetBlockSaysWhenThePriceIsForALongPrompt(t *testing.T) {
	long := cardFee10k
	long.Steps = &models.PriceSteps{List: []models.PriceStep{{MinPromptTokens: 1, Card: models.PriceCard{Request: 0.02}}}}
	for _, tc := range []struct {
		name   string
		card   models.PriceCard
		budget float64
		want   bool
	}{
		{"some left", long, 0.05, true},
		{"nothing left", long, 0.04, false},
		{"one price for every prompt", cardFee10k, 0.025, false},
	} {
		for _, late := range []bool{false, true} {
			name := tc.name + "/before the check"
			if late {
				name = tc.name + "/after the check"
			}
			t.Run(name, func(t *testing.T) {
				p := testPlugin(nil, tc.card, nil)
				third := inRun(call(t, 0), "run-long", tc.budget)
				if late {
					if refusal := p.CallCap(third, nil); refusal != nil {
						t.Fatal(refusal)
					}
				}
				for range 2 {
					if refusal := admit(p, inRun(call(t, 0), "run-long", tc.budget), nil); refusal != nil {
						t.Fatal(refusal)
					}
				}
				if !late {
					if refusal := p.CallCap(third, nil); refusal != nil {
						t.Fatal(refusal)
					}
				}
				refusal := p.ProcessRequest(bg, third).Error
				wantRefusal(t, refusal, http.StatusPaymentRequired, CodeBudgetExhausted, models.LimitSourceAgentBudget)
				if got := strings.HasSuffix(refusal.Message, ". "+billing.LongPromptReason); got != tc.want {
					t.Fatalf("names the price for long prompts: %v, want %v: %s", got, tc.want, refusal.Message)
				}
			})
		}
	}
}
