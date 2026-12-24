package server

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// errStoredModelUnchecked refuses a request whose model could not be read,
// for a key that may only use some models.
func errStoredModelUnchecked() *models.APIError {
	return models.ErrForbidden("The model this request runs on could not be checked for this API key.")
}

// keyModelRestricted reports whether rc's key may only use some models: it
// has an allowed-models list, or access groups on a gateway that has them (a
// request a license authorized has the "internal" group once
// applyLicenseInternalGroup has run).
func (h *Handlers) keyModelRestricted(rc *models.RequestContext) bool {
	if rc.Metadata[metaKeyAllowedModels] != "" {
		return true
	}
	if rc.Metadata["key_access_groups"] != "" && h.accessGroupChecker.IsEnabled() {
		return true
	}
	return h.engine != nil && h.engine.HasModelAdmission()
}

// storedModelACL holds a model-restricted key to the model a run uses when the
// request names none: the model stored on the assistant or on the run, which
// lookupPath reads from the provider with the credentials the request is
// sent with (ap). The key's allowed models, access groups, and RBAC model
// admission are checked on it as on a model the request names. A lookup that
// fails or finds no model refuses the request, since the model it would run on
// is unknown. A request that names a model (checked already, on that model)
// and a key with no model list, no access groups, and no RBAC model admission
// pass without a lookup.
func (h *Handlers) storedModelACL(ctx context.Context, rc *models.RequestContext, ap providers.AssistantsProvider, lookupPath string) *models.APIError {
	if rc.Model != "" || !h.keyModelRestricted(rc) {
		return nil
	}
	model, refusal := lookupStoredModel(ctx, ap, lookupPath)
	if refusal != nil {
		return refusal
	}
	// OpenAI stores the model without the provider prefix, while key or RBAC
	// model lists may name it with one ("openai/gpt-4o-mini"). Try both forms
	// and accept the first admitted candidate.
	candidates := []string{model}
	if !strings.HasPrefix(model, openAIProviderID+"/") {
		candidates = append(candidates, openAIProviderID+"/"+model)
	}
	defer func() { rc.Model = "" }()
	var firstErr *models.APIError
	for _, candidate := range candidates {
		rc.Model = candidate
		if apiErr := h.keyModelACL(rc); apiErr != nil {
			if firstErr == nil {
				firstErr = apiErr
			}
			continue
		}
		if h.engine != nil {
			if apiErr := h.engine.AdmitModel(ctx, rc, candidate); apiErr != nil {
				if firstErr == nil {
					firstErr = apiErr
				}
				continue
			}
		}
		return nil
	}
	return firstErr
}

// lookupStoredModel reads the "model" of the object at path (an assistant or
// a run) from the provider. It refuses when path is "", the provider does not
// answer 200, or the answer names no model; a provider without the API gets
// the refusal that says so.
func lookupStoredModel(ctx context.Context, ap providers.AssistantsProvider, path string) (string, *models.APIError) {
	if path == "" {
		return "", errStoredModelUnchecked()
	}
	body, status, _, err := ap.ProxyAssistantsRequest(ctx, http.MethodGet, path, nil, nil)
	var apiErr *models.APIError
	if errors.As(err, &apiErr) && apiErr.Code == "route_not_supported_upstream" {
		return "", apiErr
	}
	if err != nil || status != http.StatusOK {
		return "", errStoredModelUnchecked()
	}
	var obj struct {
		Model string `json:"model"`
	}
	if json.Unmarshal(body, &obj) != nil || obj.Model == "" {
		return "", errStoredModelUnchecked()
	}
	return obj.Model, nil
}

// assistantLookupPath is the path an assistant's stored model is read from,
// or "" when assistantID is not a plain id.
func assistantLookupPath(assistantID string) string {
	if !plainAssistantsID(assistantID) {
		return ""
	}
	return "/v1/assistants/" + assistantID
}

// runLookupPath is the path a run's stored model is read from, or "" when
// either id is not a plain id.
func runLookupPath(threadID, runID string) string {
	if !plainAssistantsID(threadID) || !plainAssistantsID(runID) {
		return ""
	}
	return "/v1/threads/" + threadID + "/runs/" + runID
}

// plainAssistantsID reports whether id is a non-empty run of letters, digits,
// "_" and "-", as OpenAI's asst_, thread_ and run_ ids are, so it stays one
// path segment.
func plainAssistantsID(id string) bool {
	if id == "" {
		return false
	}
	for _, c := range id {
		if !(c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z' || c >= '0' && c <= '9' || c == '_' || c == '-') {
			return false
		}
	}
	return true
}
