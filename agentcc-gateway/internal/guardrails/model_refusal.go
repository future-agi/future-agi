package guardrails

import (
	"context"
	"log/slog"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// ModelRule is a check that can decide about the model by computing alone.
type ModelRule interface {
	// ReadsModel says whether this one's rule does.
	ReadsModel() bool
}

// logFirstModelRefusal tells the operator, once for each key, that a policy of the key
// refused a request in Google's own format for its model. Checks read the model of such a
// request since this version, so an application can meet a refusal that it did not have.
func (p *GuardrailPlugin) logFirstModelRefusal(ctx context.Context, rc *models.RequestContext, pol *tenant.KeyGuardrailPolicy, c orgCheck, input *CheckInput) {
	rule, ok := c.g.(ModelRule)
	if !ok || !rule.ReadsModel() || rc.Request != nil || input.Request == nil || rc.EndpointType != "genai_generate" && rc.EndpointType != "genai_stream" {
		return
	}
	request, unnamed := *input.Request, *input
	request.Model, unnamed.Request = "", &request
	if !c.g.Check(ctx, &unnamed).Pass {
		return // refused without a model too, as before
	}
	_, keyID := selectedPrincipal(rc)
	if _, logged := p.modelRefusals.LoadOrStore(keyID, struct{}{}); !logged {
		slog.Info("a guardrail policy refused a request in the Gemini format for its model; its checks read the model of such requests now",
			"key_id", keyID, "policy_id", pol.ID, "guardrail", c.name, "request_id", rc.RequestID)
	}
}
