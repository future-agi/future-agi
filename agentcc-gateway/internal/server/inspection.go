package server

import (
	"context"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// prepareTextInspection declares an operation that supports both input and
// output guardrail inspection and marks the canonical input payload complete
// when already present on rc.Request and fully text-projectable. Pass-through
// handlers whose request text lives on rc.PassThrough complete input lazily
// inside the guardrail plugin only when a key-scoped policy applies.
func prepareTextInspection(ctx context.Context, rc *models.RequestContext, operation string) {
	prepareInspectionContract(ctx, rc, models.InspectionContract{
		Operation: operation,
		Input:     models.InspectionSupported,
		Output:    models.InspectionSupported,
	})
}

// prepareInputOnlyInspection declares an operation whose input carries text
// that guardrails can inspect and whose output is non-text (e.g. embeddings or
// token counts).
func prepareInputOnlyInspection(ctx context.Context, rc *models.RequestContext, operation, outputNAReason string) {
	prepareInspectionContract(ctx, rc, models.InspectionContract{
		Operation: operation,
		Input:     models.InspectionSupported,
		Output:    models.InspectionNotApplicable,
		Reason:    outputNAReason,
	})
}

// prepareOutputOnlyInspection declares an operation that inspects only a stored
// or refreshed model output (e.g. GET /v1/responses/{id}).
func prepareOutputOnlyInspection(ctx context.Context, rc *models.RequestContext, operation, inputNAReason string) {
	prepareInspectionContract(ctx, rc, models.InspectionContract{
		Operation: operation,
		Input:     models.InspectionNotApplicable,
		Output:    models.InspectionSupported,
		Reason:    inputNAReason,
	})
}

func prepareInspectionContract(ctx context.Context, rc *models.RequestContext, contract models.InspectionContract) {
	if rc == nil {
		return
	}
	if rc.Inspection == nil && ctx != nil {
		rc.Inspection = models.InspectionFromContext(ctx)
	}
	if rc.Inspection == nil {
		rc.Inspection = models.NewInspectionState(contract)
	}
	rc.AfterSelectedGuardrailRequest(func() {
		if rc.GuardrailInputUnsupported != "" {
			return
		}
		request := rc.Request
		if rc.GuardrailRequest != nil {
			request = rc.GuardrailRequest
		}
		if rc.SelectedGuardrailRequest() != nil {
			request = rc.SelectedGuardrailRequest()
		}
		if completeTextRequest(request) {
			rc.Inspection.Complete(models.InspectionInput, request)
		}
	})
}

// completeOutputInspection records a complete output payload receipt on
// rc.Inspection before post-stage guardrails evaluate key-scoped output checks.
// It records nothing for a key without a policy.
func completeOutputInspection(rc *models.RequestContext) {
	if rc == nil || rc.Inspection == nil || rc.GuardrailOutputUnsupported != "" || rc.KeyHasNoPolicy() {
		return
	}
	response := rc.Response
	if rc.GuardrailResponse != nil {
		response = rc.GuardrailResponse
	}
	if rc.SelectedGuardrailResponse != nil {
		response = rc.SelectedGuardrailResponse
	}
	if completeTextResponse(response) {
		rc.Inspection.Complete(models.InspectionOutput, response)
	}
}

func chatOperationFor(rc *models.RequestContext) string {
	if rc != nil {
		switch rc.EndpointType {
		case "anthropic_messages":
			return "anthropic.messages"
		case "responses":
			return "responses.create"
		}
	}
	return "chat.completions"
}
