package guardrails

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// askedRule refuses every request, and counts how often it is asked.
type askedRule struct {
	readsModel bool
	asked      int
}

func (g *askedRule) Name() string     { return "asked" }
func (g *askedRule) Stage() Stage     { return StagePre }
func (g *askedRule) ReadsModel() bool { return g.readsModel }
func (g *askedRule) Check(context.Context, *CheckInput) *CheckResult {
	g.asked++
	return &CheckResult{}
}

// A rule is asked a second time, without the model, only when it reads the model of a
// request in Google's own format.
func TestAnotherRuleIsNotAskedAgainForTheLog(t *testing.T) {
	for _, tc := range []struct {
		name       string
		readsModel bool
		endpoint   string
		translated *models.ChatCompletionRequest
		want       int
	}{
		{"a rule on the model", true, "genai_generate", nil, 1},
		{"streamed", true, "genai_stream", nil, 1},
		{"a rule on the text", false, "genai_generate", nil, 0},
		{"translated", true, "genai_generate", &models.ChatCompletionRequest{}, 0},
		{"another API", true, "responses", nil, 0},
	} {
		rule := &askedRule{readsModel: tc.readsModel}
		p := NewPlugin(nil, nil, nil, nil, nil)
		rc := &models.RequestContext{EndpointType: tc.endpoint, Request: tc.translated}
		p.logFirstModelRefusal(t.Context(), rc, &tenant.KeyGuardrailPolicy{ID: "p"}, orgCheck{name: "asked", g: rule}, &CheckInput{Request: &models.ChatCompletionRequest{Model: "first"}})
		if rule.asked != tc.want {
			t.Errorf("%s: asked %d times more, want %d", tc.name, rule.asked, tc.want)
		}
	}
}
