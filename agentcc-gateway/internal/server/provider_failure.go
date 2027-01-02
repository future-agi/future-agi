package server

import (
	"errors"
	"fmt"
	"net/http"
	"strconv"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/routing/eligibility"
)

// Provider failures as the client gets them (DX-ERRORS-1). An error a
// provider answered with, or a provider that could not be reached, reaches
// the caller naming that provider, with a well-formed code and the
// provider's own message under metadata.provider_message, so it is never
// mistaken for the gateway's own refusal. A provider that rejects the
// credential the gateway called it with (HTTP 401, or a 403 that does not
// name the model, the account's plan or its billing) is answered 502
// provider_auth_failed: the caller's gateway key was accepted, and a 401
// would send them rotating it (and carry the gateway's own Bearer
// challenge). That answer is the gateway's own sentence for whoever owns
// the credential and carries none of the provider's text, in the message or
// the metadata.
//
// Only the answer written to the client changes: retries, failover, the
// circuit breaker, request logs and billing all see the provider's error as
// the adapter built it.

// codeProviderAuthFailed is the code of a provider's 401 or credential-level 403.
const codeProviderAuthFailed = "provider_auth_failed"

// codeProviderModelNotPermitted is the code of a provider's model/policy-level 403
// (e.g. a banned or unpermitted model while the saved provider API key works).
const codeProviderModelNotPermitted = "provider_model_not_permitted"

// stampProvider records on err, a provider call's error, the ID of the
// provider that was called, and what the client is told if the model is gone there
// (rc.Ended), when err is that provider's own failure and no
// provider is recorded on it yet. It runs where the call was made, so the
// answer names the provider that failed even after a fallback hop has moved
// rc.Provider elsewhere. The error is the adapter's, made for this call and
// not yet shared.
func stampProvider(rc *models.RequestContext, err error, providerID string) {
	var apiErr *models.APIError
	if providerID == "" || !errors.As(err, &apiErr) || apiErr.Provider != "" || !isProviderFailure(apiErr) {
		return
	}
	apiErr.Provider = providerID
	if rc != nil && rc.Ended.Provider == providerID {
		apiErr.ModelEnded = rc.Ended.Reason
	}
}

// isProviderFailure reports whether e is a provider's failure: the
// provider's own error answer (ProviderStatus), or an upstream_error the
// gateway made for a provider that answered badly or not at all.
func isProviderFailure(e *models.APIError) bool {
	return e.ProviderStatus > 0 || e.Type == models.ErrTypeUpstream
}

// providerFailure is err as the client gets it: a provider's failure
// (isProviderFailure) rewritten to name the provider, rc.Provider when the
// call did not record one; any other error unchanged. The result is a new
// error; err itself is never modified.
func providerFailure(rc *models.RequestContext, err error) error {
	var apiErr *models.APIError
	if err == nil || !errors.As(err, &apiErr) || hasProviderMetadata(apiErr.Metadata) || !isProviderFailure(apiErr) {
		return err
	}
	rawName := apiErr.Provider
	if rawName == "" && rc != nil {
		rawName = rc.Provider
	}
	owner := credentialOwner(rc)
	displayName := externalProviderName(rawName, owner)
	out := attributeProviderFailure(apiErr, displayName, owner)
	sayModelEnded(rc, apiErr, rawName, out)
	waitForAccount(rc, out)
	return out
}

// sayModelEnded makes out, provider name's failure e as the client gets it, the 410
// model_expired with the replacement when the provider answered that the model is gone
// and its vendor's day for it is past. That is said of the model that e's attempt asked
// for: by e itself where the call recorded it (stampProvider), by rc.Ended on a route
// with one attempt. The provider's own answer stays in the metadata, and in e for
// failover, retries and the log.
func sayModelEnded(rc *models.RequestContext, e *models.APIError, name string, out *models.APIError) {
	reason := e.ModelEnded
	if e.Provider == "" && rc != nil && rc.Ended.Provider == name {
		reason = rc.Ended.Reason
	}
	if reason == "" || !routing.IsModelGone(e) {
		return
	}
	ended := (&Verdict{Code: eligibility.CodeModelExpired, Message: reason, Status: http.StatusGone}).apiError()
	out.Status, out.Type, out.Code, out.Message = ended.Status, ended.Type, ended.Code, ended.Message
	if meta, ok := out.Metadata.(map[string]any); ok {
		meta["reason"] = ended.Code
	}
}

// endedModelFailure is err, a job's: as the client gets it when the model is gone, as it
// came otherwise.
func endedModelFailure(rc *models.RequestContext, err error) error {
	var failed *models.APIError
	if errors.As(err, &failed) && failed.ModelEnded != "" && routing.IsModelGone(failed) {
		return providerFailure(rc, err)
	}
	return err
}

// waitForAccount sets the wait of failure, a provider's as the client gets it,
// when it is a connected account's 429: the next call can be served when the
// account has rested, which is never as long as a provider can ask, or at once by
// something else (metaAccountPoolWait). Call it after the outcome is recorded.
func waitForAccount(rc *models.RequestContext, failure *models.APIError) {
	meta, _ := failure.Metadata.(map[string]any)
	if rc == nil || rc.Metadata[metaAccountPoolWait] == "" || meta["provider_status"] != http.StatusTooManyRequests {
		return
	}
	if own, known := accountPoolOutcomeOwner(rc, rc.Metadata["account_pool_id"]); own || !known {
		failure.RetryAfter = ""
		failure.RetryAfterSec, _ = strconv.Atoi(rc.Metadata[metaAccountPoolWait])
	}
}

// Whose credential a provider call was made with, for the message of a
// provider_auth_failed.
const (
	credentialOrg     = "org"      // the organization's own provider key
	credentialPool    = "pool"     // a pooled OAuth Connected Account
	credentialManaged = "managed"  // Future AGI's key (Future AGI credits)
	credentialGateway = "platform" // the gateway's configured key
)

// credentialOwner is whose credential rc's provider call used.
func credentialOwner(rc *models.RequestContext) string {
	if rc == nil {
		return credentialGateway
	}
	switch {
	case rc.Metadata["billing_mode"] == billingManaged:
		return credentialManaged
	case rc.Metadata["account_pool_id"] != "":
		return credentialPool
	case rc.Metadata["billing_mode"] == billingBYOK || rc.CredentialSource == "org":
		return credentialOrg
	}
	return credentialGateway
}

// attributeProviderFailure is e answered as provider name's failure, made
// with owner's credential.
func attributeProviderFailure(e *models.APIError, name, owner string) *models.APIError {
	if hasProviderMetadata(e.Metadata) {
		return e
	}
	name = externalProviderName(name, owner)
	status := e.ProviderStatus
	if status == 0 {
		status = e.UpstreamStatus
	}
	// The provider's text reaches the caller here, in the message, the type,
	// the code and the metadata, so it loses every value registered with
	// models.AddConfigSecrets as well as its URL credentials here, where it is
	// first copied, rather than only in the writer that sends it: a dialect's
	// writer may not be the only one to redact it.
	providerMessage := models.RedactForCaller(e.Message)
	// UpstreamStatus can be the gateway's synthetic 502 (for example an
	// empty stream). Only ProviderStatus proves an HTTP error from upstream.
	meta := copyErrorMetadata(e.Metadata)
	meta["provider"], meta["provider_status"], meta["provider_message"] = name, e.ProviderStatus, providerMessage
	if e.ProviderStatus > 0 {
		if e.Type != "" && !e.SynthesizedType {
			meta["provider_type"] = models.RedactForCaller(e.Type)
		}
		// An adapter that answered provider_error for a code of the
		// gateway's (models.ReserveGatewayCode) kept the provider's own.
		if _, kept := meta["provider_code"]; !kept && wellFormedProviderCode(e.Code) && !e.SynthesizedCode {
			meta["provider_code"] = models.RedactForCaller(e.Code)
		}
	}
	if e.ProviderStatus > 0 {
		if class := routing.ClientErrorClass(e, e.ProviderStatus); class != "" {
			meta["error_class"] = class
		}
	}
	out := &models.APIError{
		Status:        e.Status,
		Type:          models.RedactForCaller(e.Type),
		Code:          models.RedactForCaller(e.Code),
		Param:         e.Param,
		Metadata:      meta,
		RetryAfter:    sanitizeRetryAfter(e.RetryAfter),
		RetryAfterSec: e.RetryAfterSec,
		DetailCode:    e.DetailCode,
	}
	// A provider's answer never reaches the client with one of the gateway's
	// own refusal codes, whichever adapter built it; its code is kept in
	// provider_code above.
	if e.ProviderStatus > 0 && models.IsGatewayCode(out.Code) {
		out.Code = models.CodeProviderError
	}
	who := providerLabel(name)

	if status == http.StatusForbidden && routing.IsModelPolicyForbidden(e) {
		out.Status = http.StatusForbidden
		out.Type = models.ErrTypeUpstream
		out.Code = codeProviderModelNotPermitted
		out.Message = fmt.Sprintf("%s did not permit this model for this account (HTTP 403): %s", who, providerMessage)
		return out
	}

	// A 403 about the account's credits or billing is answered as a 402 is.
	if status == http.StatusUnauthorized || (status == http.StatusForbidden && !routing.IsBillingForbidden(e)) ||
		(status == http.StatusBadRequest && isBadRequestAuthFailure(e)) {
		meta["error_class"] = routing.ClientClassProviderAuth
		out.Status, out.Type, out.Code = http.StatusBadGateway, models.ErrTypeUpstream, codeProviderAuthFailed
		out.Message = providerAuthMessage(name, owner, status)
		if status == http.StatusForbidden && routing.IsContentModerationBlock(e) {
			out.Message = fmt.Sprintf("%s refused this request because of its content (HTTP 403). This is not a problem with an API key.", who)
		}
		out.RetryAfter = ""
		delete(meta, "provider_message")
		return out
	}

	if out.Status >= http.StatusInternalServerError || out.Type == "" || e.SynthesizedType {
		out.Type = models.ErrTypeUpstream
	}
	if !wellFormedProviderCode(out.Code) || e.SynthesizedCode {
		out.Code = fmt.Sprintf("provider_%d", status)
	}
	// A 404 from the org's own provider is most often its base_url or
	// api_format, not the model: say where to look.
	hint := ""
	if status == http.StatusNotFound && owner == credentialOrg {
		hint = " (check that provider's base_url and api_format on the Gateway Providers page)"
	}
	switch {
	case e.ProviderStatus > 0:
		out.Message = fmt.Sprintf("%s returned HTTP %d%s: %s", who, status, hint, providerMessage)
	case status == 0:
		out.Message = fmt.Sprintf("%s could not be reached: %s", who, providerMessage)
	default:
		out.Message = fmt.Sprintf("%s failed%s: %s", who, hint, providerMessage)
	}
	return out
}

// isBadRequestAuthFailure reports whether an upstream HTTP 400 response is a
// provider API key rejection (for example Google's INVALID_ARGUMENT with
// "API key not valid. Please pass a valid API key.").
func isBadRequestAuthFailure(e *models.APIError) bool {
	if e == nil {
		return false
	}
	if strings.EqualFold(strings.TrimSpace(e.Code), "api_key_invalid") {
		return true
	}
	msg := strings.ToLower(e.Message)
	for _, phrase := range []string{
		"api key not valid",
		"please pass a valid api key",
		"api_key_invalid",
		"api key expired",
		"api key is expired",
	} {
		if strings.Contains(msg, phrase) {
			return true
		}
	}
	return false
}

// withErrorClass is e as a stream's error event carries it: a provider's
// failure gets its metadata.error_class (when it has one and e has none yet).
// The result is a copy; e itself is never modified.
func withErrorClass(e *models.APIError) *models.APIError {
	if e == nil || e.ProviderStatus <= 0 {
		return e
	}
	class := routing.ClientErrorClass(e, e.ProviderStatus)
	if class == "" && e.ProviderStatus == http.StatusBadRequest && isBadRequestAuthFailure(e) {
		class = routing.ClientClassProviderAuth
	}
	if class == "" {
		return e
	}
	meta := copyErrorMetadata(e.Metadata)
	if _, has := meta["error_class"]; has {
		return e
	}
	meta["error_class"] = class
	out := *e
	out.Metadata = meta
	return &out
}

// providerAuthMessage says that provider name rejected owner's credential
// with status, and that the caller's gateway key is not the problem. It
// carries nothing the provider wrote.
func providerAuthMessage(name, owner string, status int) string {
	switch owner {
	case credentialPool:
		yours := "Your connected OAuth account"
		if name != "" {
			yours = fmt.Sprintf("Your connected %q OAuth account", name)
		}
		if status == http.StatusUnauthorized || status == http.StatusBadRequest {
			return fmt.Sprintf("%s was rejected by the provider (HTTP %d). Re-authenticate or refresh this account on the Connected Accounts page; your gateway API key is valid.", yours, status)
		}
		return fmt.Sprintf("%s does not have permission for this request (HTTP %d). Check the account's plan, scopes, or permissions on the Connected Accounts page; your gateway API key is valid.", yours, status)
	case credentialOrg:
		yours := "Your provider"
		if name != "" {
			yours = fmt.Sprintf("Your provider %q", name)
		}
		return fmt.Sprintf("%s rejected the API key saved for it (HTTP %d). Update that key on the Gateway Providers page; your gateway API key is valid.", yours, status)
	case credentialManaged:
		return fmt.Sprintf("%s rejected Future AGI's credential for it (HTTP %d). This is not a problem with your API key; retry later, and contact Future AGI support if it persists.", providerLabel(name), status)
	default:
		return fmt.Sprintf("%s rejected the credential this gateway is configured with for it (HTTP %d). This is not a problem with your API key; the gateway's operator must update that provider's key.", providerLabel(name), status)
	}
}

// externalProviderName white-labels internal managed upstream vendor IDs
// (such as "vercel", "vercel-managed", or "openrouter") in customer-facing
// error metadata and messages while leaving org/BYOK/platform names intact.
func externalProviderName(id, owner string) string {
	if owner != credentialManaged || id == "" {
		return id
	}
	lower := strings.ToLower(strings.TrimSpace(id))
	if config.IsVercel(id) || strings.Contains(lower, "vercel") || strings.Contains(lower, "openrouter") {
		return managedProviderLabel
	}
	return id
}

// providerLabel names provider id in a sentence.
func providerLabel(id string) string {
	if id == "" {
		return "The provider"
	}
	return fmt.Sprintf("Provider %q", id)
}

// wellFormedProviderCode reports whether code is a code a client can match
// on: not empty, and not a bare "provider_" naming nothing.
func wellFormedProviderCode(code string) bool {
	return code != "" && code != "provider_"
}

// sanitizeRetryAfter returns an upstream Retry-After header value worth passing
// on (RFC 9110 section 10.2.3): non-negative delay-seconds or a valid
// HTTP-date, and nothing else.
func sanitizeRetryAfter(raw string) string {
	v := strings.TrimSpace(raw)
	if v == "" || len(v) > 64 {
		return ""
	}
	allDigits := true
	for i := 0; i < len(v); i++ {
		if v[i] < '0' || v[i] > '9' {
			allDigits = false
			break
		}
	}
	if allDigits {
		n, err := strconv.Atoi(v)
		if err != nil || n < 0 {
			return ""
		}
		return strconv.Itoa(n)
	}
	if _, err := http.ParseTime(v); err == nil {
		return v
	}
	return ""
}
