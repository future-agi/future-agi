package routing

import (
	"slices"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A candidate that is taken only when nobody else fits stays out of the choice, of the
// chain and of the comparison of the others, and the decision says why.
func TestChooseAutoLeavesOutWhatItTakesOnlyAlone(t *testing.T) {
	req := &models.ChatCompletionRequest{Messages: []models.Message{userMsg("hello")}}
	pool := autoPool()
	plain, err := ChooseAuto(req, pool, AutoPolicy{})
	if err != nil {
		t.Fatal(err)
	}
	extra := pool[0]
	extra.Model, extra.OnlyAlone = "brand-new", true
	d, err := ChooseAuto(req, append(slices.Clone(pool), extra), AutoPolicy{})
	if err != nil {
		t.Fatal(err)
	}
	if d.Model != plain.Model || !slices.Equal(d.Fallbacks, plain.Fallbacks) || !slices.Equal(d.More, plain.More) {
		t.Errorf("%s, then %v and %v; without the new model %s, then %v and %v", d.Model, d.Fallbacks, d.More, plain.Model, plain.Fallbacks, plain.More)
	}
	if !slices.Contains(d.Rejected, AutoRejection{Model: "brand-new", Reason: AutoOnlyWhenNamedReason}) {
		t.Errorf("rejected = %+v", d.Rejected)
	}
	if d, err := ChooseAuto(req, []AutoCandidate{extra}, AutoPolicy{}); err != nil || d.Model != "brand-new" {
		t.Errorf("alone: %+v, %v", d, err)
	}
}
