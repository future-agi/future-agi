package server

import (
	"context"
	"encoding/json"
	"log/slog"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/responses"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A background response's usage is known only once the provider has finished
// it, long after the request that created it was priced and logged. The stored
// response therefore says who pays for it, and the first GET that reads the
// final answer, on any replica, books the cost for that request.

const backgroundBookingTimeout = 10 * time.Second

// responsePayer is what pricing, the budgets and the request log need to know
// about the request that created a background response. It is stored with the
// response: it names the key by its ID, never by its secret, and has nothing
// of the prompt.
type responsePayer struct {
	RequestID      string            `json:"request_id"`
	StartedAt      time.Time         `json:"started_at"`
	Provider       string            `json:"provider"`
	Model          string            `json:"model"`
	RequestedModel string            `json:"requested_model,omitempty"`
	RoutedModel    string            `json:"routed_model,omitempty"`
	FallbackModel  string            `json:"fallback_model,omitempty"`
	User           string            `json:"user,omitempty"`
	Metadata       map[string]string `json:"metadata"`
}

// payerMetadata are the request's metadata keys a payer keeps, with its tags.
var payerMetadata = []string{
	"org_id", tenant.MetadataKeyOrgID,
	"auth_key_id", "auth_key_name", "auth_key_owner", "key_type", "key_team", "rbac_team",
	"billing_mode", models.MetadataKeyBilling, "model_alias", "fallback_model",
}

// backgroundPayer is the payer of the background response that rc created, or
// nil when its answer already had usage and is priced with rc.
func backgroundPayer(rc *models.RequestContext) []byte {
	if rc.UsageForAccounting() != nil {
		return nil
	}
	payer := responsePayer{
		RequestID:      rc.RequestID,
		StartedAt:      rc.StartTime,
		Provider:       rc.Provider,
		Model:          rc.Model,
		RequestedModel: rc.RequestedModel,
		RoutedModel:    rc.RoutedModel,
		FallbackModel:  rc.FallbackModel,
		User:           rc.UserID,
		Metadata:       make(map[string]string),
	}
	if rc.Agent.UserID != "" {
		payer.User = rc.Agent.UserID
	}
	for _, k := range payerMetadata {
		if v := rc.Metadata[k]; v != "" {
			payer.Metadata[k] = v
		}
	}
	for k, v := range rc.Metadata {
		if strings.HasPrefix(k, "tag:") {
			payer.Metadata[k] = v
		}
	}
	if orgInstanceServed(rc) {
		payer.Metadata["org_provider"] = "true"
	}
	data, err := json.Marshal(payer)
	if err != nil {
		slog.Error("responses: the payer of a background response cannot be stored", "request_id", rc.RequestID, "error", err)
		return nil
	}
	return data
}

// bookBackgroundAnswer books the cost of answer, the final answer of stored, to
// the request that created it: once, whether or not the answer is then served.
// An error means that the payer could not be read, so the next GET books it.
// A response stored before payers were is not booked.
func (h *Handlers) bookBackgroundAnswer(ctx context.Context, stored *responses.StoredResponse, answer []byte) error {
	model, usage := responsesUsage(answer)
	if usage == nil {
		return nil
	}
	data, err := h.responsesStore.TakePayerErr(stored)
	if err != nil || data == nil {
		return err
	}
	var payer responsePayer
	if err := json.Unmarshal(data, &payer); err != nil {
		slog.Error("responses: a background response is not billed: its payer cannot be read", "response_id", stored.ID, "error", err)
		return nil
	}

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.RequestID = payer.RequestID
	rc.StartTime = payer.StartedAt // the time it is priced and logged at
	rc.EndpointType = "responses"
	rc.Provider = payer.Provider
	rc.Model = payer.Model
	rc.RequestedModel = payer.RequestedModel
	rc.RoutedModel = payer.RoutedModel
	rc.FallbackModel = payer.FallbackModel
	rc.ResolvedModel = model
	rc.UserID = payer.User
	for k, v := range payer.Metadata {
		rc.Metadata[k] = v
	}
	if paidFromPrepaidCredit(rc) {
		// refuseUnpricedBackground refuses these before the provider is called.
		slog.Error("responses: a background response is not billed: it was paid from prepaid credit", "request_id", payer.RequestID, "response_id", stored.ID)
		return nil
	}
	rc.Response = &models.ChatCompletionResponse{Model: model, Usage: usage}
	rc.Flags.NoAnswerToCheck = true
	rc.Flags.SettlesRequest = true
	// The payer is taken, so this is the one chance: it does not end with the
	// caller's request, and a failure does not hold back the paid answer.
	ctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), backgroundBookingTimeout)
	defer cancel()
	if apiErr := h.engine.RunResponsePlugins(ctx, rc, "cost", "budget", "keyscope", "logging"); apiErr != nil {
		slog.Error("responses: a background response's cost was not booked in full", "request_id", payer.RequestID, "response_id", stored.ID, "error", apiErr)
	}
	return nil
}
