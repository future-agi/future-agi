package server

import (
	"context"
	"encoding/json"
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

// validateAssistantID rejects path-traversal or control characters in a run
// request's assistant_id with 400 invalid_assistant_id before any lookup.
func validateAssistantID(id string) *models.APIError {
	if id == "" {
		return nil
	}
	if strings.ContainsAny(id, "/\\?#") || strings.Contains(id, "..") {
		return models.ErrBadRequest("invalid_assistant_id", "assistant_id contains invalid characters")
	}
	for _, ch := range id {
		if ch < 0x20 || ch == 0x7f {
			return models.ErrBadRequest("invalid_assistant_id", "assistant_id contains invalid characters")
		}
	}
	return nil
}

// keyModelRestricted reports whether rc's key or pipeline enforces model-level
// restrictions: the key has an allowed-models list, access groups on a gateway
// that defines them (including a license-authorized request pinned to "internal"
// by applyLicenseInternalGroup), or a pipeline plugin implementing ModelAdmission
// (such as RBAC).
func (h *Handlers) keyModelRestricted(rc *models.RequestContext) bool {
	if rc.Metadata[metaKeyAllowedModels] != "" {
		return true
	}
	if rc.Metadata["key_access_groups"] != "" && h.accessGroupChecker.IsEnabled() {
		return true
	}
	return h.engine != nil && h.engine.HasModelAdmission()
}

// storedModelACL holds a model-restricted key or RBAC-governed caller to the
// model a run uses when the request names none: the model stored on the
// assistant or on the run, which lookupPath reads from the provider with the
// credentials the request is sent with (ap). Both the key's allowed models /
// access groups (keyModelACL) and pipeline ModelAdmission checks (AdmitModel)
// are checked against the stored model and, when unprefixed, its "openai/"
// form. A lookup that fails or finds no model refuses the request, since the
// model it would run on is unknown. A request that names a model (checked
// already) and an unrestricted caller pass without a lookup.
func (h *Handlers) storedModelACL(ctx context.Context, rc *models.RequestContext, ap providers.AssistantsProvider, lookupPath string) *models.APIError {
	if rc.Model != "" || !h.keyModelRestricted(rc) {
		return nil
	}
	if h.engine != nil && h.engine.HasModelAdmission() {
		if apiErr := h.engine.CheckAccess(ctx, rc); apiErr != nil {
			return apiErr
		}
	}
	model, ok := lookupStoredModel(ctx, ap, lookupPath)
	if !ok {
		return errStoredModelUnchecked()
	}
	candidates := []string{model}
	if !strings.HasPrefix(model, openAIProviderID+"/") {
		candidates = append(candidates, openAIProviderID+"/"+model)
	}
	defer func() { rc.Model = "" }()
	var firstKeyErr, firstRBACErr *models.APIError
	keyAllowed, rbacAllowed := false, h.engine == nil
	for _, candidate := range candidates {
		rc.Model = candidate
		if !keyAllowed {
			if apiErr := h.keyModelACL(rc); apiErr != nil {
				if firstKeyErr == nil {
					firstKeyErr = apiErr
				}
			} else {
				keyAllowed = true
			}
		}
		if !rbacAllowed {
			if apiErr := h.engine.AdmitModel(ctx, rc, candidate); apiErr != nil {
				if firstRBACErr == nil {
					firstRBACErr = apiErr
				}
			} else {
				rbacAllowed = true
			}
		}
		if keyAllowed && rbacAllowed {
			return nil
		}
	}
	if !keyAllowed {
		return firstKeyErr
	}
	return firstRBACErr
}

// lookupStoredModel reads the "model" of the object at path (an assistant or
// a run) from the provider. ok is false when path is "", the provider does
// not answer 200, or the answer names no model.
func lookupStoredModel(ctx context.Context, ap providers.AssistantsProvider, path string) (string, bool) {
	if path == "" {
		return "", false
	}
	body, status, _, err := ap.ProxyAssistantsRequest(ctx, http.MethodGet, path, nil, nil)
	if err != nil || status != http.StatusOK {
		return "", false
	}
	var obj struct {
		Model string `json:"model"`
	}
	if json.Unmarshal(body, &obj) != nil || obj.Model == "" {
		return "", false
	}
	return obj.Model, true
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
