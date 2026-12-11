package server

import "github.com/futureagi/agentcc-gateway/internal/models"

// prepareTextInspection declares an operation that supports both input and
// output guardrail inspection and marks the canonical input payload complete
// when already present on rc.Request. Pass-through handlers whose request text
// lives on rc.PassThrough complete input lazily inside the guardrail plugin
// only when a key-scoped policy applies to the caller's key.
func prepareTextInspection(rc *models.RequestContext, operation string) {
	prepareInspectionContract(rc, models.InspectionContract{
		Operation: operation,
		Input:     models.InspectionSupported,
		Output:    models.InspectionSupported,
	})
}

// prepareInputOnlyInspection declares an operation whose input carries text
// that guardrails can inspect and whose output is non-text (e.g. embeddings or
// token counts).
func prepareInputOnlyInspection(rc *models.RequestContext, operation, outputNAReason string) {
	prepareInspectionContract(rc, models.InspectionContract{
		Operation: operation,
		Input:     models.InspectionSupported,
		Output:    models.InspectionNotApplicable,
		Reason:    outputNAReason,
	})
}

// prepareOutputOnlyInspection declares an operation that inspects only a stored
// or refreshed model output (e.g. GET /v1/responses/{id}).
func prepareOutputOnlyInspection(rc *models.RequestContext, operation, inputNAReason string) {
	prepareInspectionContract(rc, models.InspectionContract{
		Operation: operation,
		Input:     models.InspectionNotApplicable,
		Output:    models.InspectionSupported,
		Reason:    inputNAReason,
	})
}

func prepareInspectionContract(rc *models.RequestContext, contract models.InspectionContract) {
	if rc == nil {
		return
	}
	if rc.Inspection == nil {
		rc.Inspection = models.NewInspectionState(contract)
	}
	if rc.GuardrailInputUnsupported != "" {
		return
	}
	if rc.SelectedGuardrailRequest != nil {
		rc.Inspection.Complete(models.InspectionInput, rc.SelectedGuardrailRequest)
	} else if rc.GuardrailRequest != nil {
		rc.Inspection.Complete(models.InspectionInput, rc.GuardrailRequest)
	} else if rc.Request != nil {
		rc.Inspection.Complete(models.InspectionInput, rc.Request)
	}
}

// completeOutputInspection records a complete output payload receipt on
// rc.Inspection before post-stage guardrails evaluate key-scoped output checks.
func completeOutputInspection(rc *models.RequestContext) {
	if rc == nil || rc.Inspection == nil || rc.GuardrailOutputUnsupported != "" {
		return
	}
	if rc.SelectedGuardrailResponse != nil {
		rc.Inspection.Complete(models.InspectionOutput, rc.SelectedGuardrailResponse)
	} else if rc.GuardrailResponse != nil {
		rc.Inspection.Complete(models.InspectionOutput, rc.GuardrailResponse)
	} else if rc.Response != nil {
		rc.Inspection.Complete(models.InspectionOutput, rc.Response)
	}
}

func chatOperationFor(rc *models.RequestContext) string {
	if rc != nil && rc.EndpointType == "anthropic_messages" {
		return "anthropic.messages"
	}
	return "chat.completions"
}
