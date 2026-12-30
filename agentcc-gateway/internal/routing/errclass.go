package routing

import (
	"context"
	"errors"
	"net"
	"net/http"
	"os"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"unicode/utf8"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
)

// MaxAttemptErrorMessage is the most characters an attempt's error_message
// keeps (plan section 6.1).
const MaxAttemptErrorMessage = 512

// ClassifyError is the error class of a failed attempt and the side its error
// came from (plan section 6.1). status is an upstream HTTP status known apart
// from err, 0 when there is none; it takes precedence over the status err
// carries. A nil err with no error status has no class.
func ClassifyError(err error, status int) (models.ErrorClass, models.ErrorOrigin) {
	if err == nil {
		if status >= http.StatusBadRequest {
			return classifyStatus(status), models.OriginUpstream
		}
		return "", ""
	}
	if reason, _, ok := SkippedHop(err); ok {
		if reason == models.ReasonSkippedInsufficientCredits {
			return models.ErrClassInsufficientCredits, models.OriginGateway
		}
		if reason == models.ReasonSkippedBudget {
			return models.ErrClassBudget, models.OriginGateway
		}
		return models.ErrClassPolicy, models.OriginGateway
	}
	if errors.Is(err, ErrCircuitOpen) {
		return models.ErrClassCircuitOpen, models.OriginGateway
	}
	// The gateway's own refusal of a call no upstream slot freed for: the
	// 503's class, from the gateway's side, as nothing was sent.
	if models.IsProviderBusy(err) {
		return models.ErrClassUpstream5xx, models.OriginGateway
	}
	if errors.Is(err, context.Canceled) {
		return models.ErrClassCancelled, models.OriginClient
	}
	if errors.Is(err, context.DeadlineExceeded) || errors.Is(err, os.ErrDeadlineExceeded) {
		return models.ErrClassTimeout, models.OriginGateway
	}
	var apiErr *models.APIError
	if errors.As(err, &apiErr) {
		return classifyAPIError(apiErr, status)
	}
	var netErr net.Error
	if errors.As(err, &netErr) {
		if netErr.Timeout() {
			return models.ErrClassTimeout, models.OriginUpstream
		}
		return models.ErrClassNetwork, models.OriginUpstream
	}
	if status >= http.StatusBadRequest {
		return classifyStatus(status), models.OriginUpstream
	}
	return models.ErrClassUnknown, models.OriginGateway
}

// classifyAPIError classifies an error the gateway or a provider adapter
// built. Adapters keep the upstream's status for a parsed error body (5xx
// mapped to 502), and put it in the code ("provider_<status>", 0 when the
// request never got an answer) when the body did not parse.
func classifyAPIError(e *models.APIError, status int) (class models.ErrorClass, origin models.ErrorOrigin) {
	if e.NotSent {
		defer func() { origin = models.OriginGateway }()
	}
	if e.Type == models.ErrTypeGatewayTimeout {
		return models.ErrClassTimeout, models.OriginGateway
	}
	if status == 0 {
		status = e.Status
		if n, ok := StatusInCode(e); ok {
			if n == 0 {
				return models.ErrClassNetwork, models.OriginUpstream
			}
			status = n
		}
	}
	if status == http.StatusForbidden && IsModelPolicyForbidden(e) {
		return models.ErrClassPolicy, models.OriginUpstream
	}
	if status == http.StatusForbidden && IsBillingForbidden(e) {
		return models.ErrClassInsufficientCredits, models.OriginUpstream
	}
	if status == http.StatusBadRequest || status == http.StatusRequestEntityTooLarge || status == http.StatusUnprocessableEntity {
		if isContentFilter(e) {
			return models.ErrClassContentFilter, models.OriginUpstream
		}
		if isContextLength(e) {
			return models.ErrClassContextLength, models.OriginUpstream
		}
	}
	if status < http.StatusBadRequest {
		return models.ErrClassUnknown, models.OriginUpstream
	}
	return classifyStatus(status), models.OriginUpstream
}

// StatusInCode is the upstream's own status that an adapter kept in
// e's code ("provider_<status>") because the error body did not parse, 0 when
// the request never got an answer. ok is false when the code carries none.
func StatusInCode(e *models.APIError) (status int, ok bool) {
	upstream, found := strings.CutPrefix(e.Code, "provider_")
	if !found {
		return 0, false
	}
	n, err := strconv.Atoi(upstream)
	if err != nil {
		return 0, false
	}
	return n, true
}

// providerStatusCodes is the HTTP status behind an adapter's named error
// code, for the adapters whose parsed error keeps the provider's error type
// in the code rather than its status: Anthropic's error types (its errors
// reference) and Google's RPC statuses (the HTTP mapping of google.rpc.Code).
var providerStatusCodes = map[string]int{
	"provider_api_error":          http.StatusInternalServerError,
	"provider_overloaded_error":   529,
	"provider_rate_limit_error":   http.StatusTooManyRequests,
	"provider_timeout_error":      http.StatusGatewayTimeout,
	"provider_UNAVAILABLE":        http.StatusServiceUnavailable,
	"provider_INTERNAL":           http.StatusInternalServerError,
	"provider_UNKNOWN":            http.StatusInternalServerError,
	"provider_DATA_LOSS":          http.StatusInternalServerError,
	"provider_DEADLINE_EXCEEDED":  http.StatusGatewayTimeout,
	"provider_RESOURCE_EXHAUSTED": http.StatusTooManyRequests,
	"provider_UNIMPLEMENTED":      http.StatusNotImplemented,
}

// UpstreamStatus is the HTTP status the provider itself answered e with,
// 0 when it is unknown: the status the adapter kept on the error, else the
// one in its code ("provider_<status>", or a named code above). Retry and
// circuit breaker lists match it beside e.Status (contract K5), so a list
// naming the provider's 503 matches the 502 the gateway answers for it.
// Failover lists match both too, with exceptions: see MatchesFailoverStatus.
func UpstreamStatus(e *models.APIError) int {
	if e.UpstreamStatus > 0 {
		return e.UpstreamStatus
	}
	if n, ok := StatusInCode(e); ok {
		return n
	}
	return providerStatusCodes[e.Code]
}

// matchesStatus reports whether codes names e's status or its upstream's.
func matchesStatus(codes map[int]bool, e *models.APIError) bool {
	if codes[e.Status] {
		return true
	}
	if up := UpstreamStatus(e); up > 0 && up != e.Status {
		return codes[up]
	}
	return false
}

// MatchesStatusCode reports whether err carries an HTTP status (or an
// upstream provider status) listed in codes.
func MatchesStatusCode(codes []int, err error) bool {
	if len(codes) == 0 || err == nil {
		return false
	}
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) {
		return false
	}
	if slices.Contains(codes, apiErr.Status) {
		return true
	}
	if up := UpstreamStatus(apiErr); up > 0 && up != apiErr.Status {
		return slices.Contains(codes, up)
	}
	return false
}

// MatchesFailoverStatus reports whether codes, a failover status list, moves a
// request that failed with err to another provider or model. Like
// MatchesStatusCode, it matches the provider's own status and the one that the
// client gets: a provider's 4xx that an adapter answers with 502, because it
// cannot parse the body or does not know its error type, moves the request as a
// 502 does. So does one that it reads from another form than the API's error
// object (APIError.FailoverAs502). Unlike there, a 401, 402, 403 or 404 of the
// gateway's own never moves a request. A provider's 403 for content moderation
// counts like any other; only the default list does not cover it (ShouldFailover).
func MatchesFailoverStatus(codes []int, err error) bool {
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) {
		return false
	}
	up := apiErr.ProviderStatus
	if up == 0 {
		up = UpstreamStatus(apiErr)
	}
	if up == 0 {
		switch apiErr.Status {
		case http.StatusUnauthorized, http.StatusPaymentRequired, http.StatusForbidden, http.StatusNotFound:
			return false
		}
	}
	return slices.Contains(codes, apiErr.Status) || slices.Contains(codes, up) ||
		apiErr.FailoverAs502 && slices.Contains(codes, http.StatusBadGateway)
}

// isModerationRefusal reports whether err is a provider's 403 for content
// moderation. A moderation code or the provider's own mark says so whatever status
// the client gets. The words of a 403 that counts as a 502, such as a text or an
// HTML page that nobody can read, do not: it moves a request as any other 502.
func isModerationRefusal(err error) bool {
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) || !IsContentModerationBlock(apiErr) {
		return false
	}
	if apiErr.Status == http.StatusBadGateway || apiErr.FailoverAs502 {
		if !IsContentModerationBlock(&models.APIError{Code: apiErr.Code, ContentModerated: apiErr.ContentModerated}) {
			return false
		}
	}
	if apiErr.ProviderStatus != 0 {
		return apiErr.ProviderStatus == http.StatusForbidden
	}
	// An outage of the gateway's own account keeps the 503 it was given.
	return UpstreamStatus(apiErr) == http.StatusForbidden && !models.IsGatewayCode(apiErr.Code)
}

// IsProviderTimeout reports whether err indicates the provider did not
// answer in time (gateway timeout, 408/504, context or network deadline).
func IsProviderTimeout(err error) bool {
	return isProviderTimeout(err)
}

// isProviderTimeout reports whether err says the provider did not answer
// in time: the gateway's timeout (the adapters' ErrGatewayTimeout), a 408 or
// 504 from the gateway or the provider, or a context, network or I/O
// deadline. The on_timeout switches act on it.
func isProviderTimeout(err error) bool {
	if errors.Is(err, context.DeadlineExceeded) || errors.Is(err, os.ErrDeadlineExceeded) {
		return true
	}
	var apiErr *models.APIError
	if errors.As(err, &apiErr) {
		if apiErr.Type == models.ErrTypeGatewayTimeout {
			return true
		}
		switch apiErr.Status {
		case http.StatusRequestTimeout, http.StatusGatewayTimeout:
			return true
		}
		switch UpstreamStatus(apiErr) {
		case http.StatusRequestTimeout, http.StatusGatewayTimeout:
			return true
		}
		return false
	}
	var netErr net.Error
	return errors.As(err, &netErr) && netErr.Timeout()
}

// classifyStatus is the class of an upstream error status.
func classifyStatus(status int) models.ErrorClass {
	switch {
	case status == http.StatusTooManyRequests:
		return models.ErrClassRateLimited
	case status == http.StatusRequestTimeout || status == http.StatusGatewayTimeout:
		return models.ErrClassTimeout
	case status >= http.StatusInternalServerError:
		return models.ErrClassUpstream5xx
	case status == http.StatusUnauthorized || status == http.StatusForbidden:
		return models.ErrClassAuth
	case status == http.StatusPaymentRequired:
		return models.ErrClassInsufficientCredits
	case status == http.StatusBadRequest || status == http.StatusUnprocessableEntity:
		return models.ErrClassInvalidRequest
	default:
		return models.ErrClassUpstream4xx
	}
}

// contextLengthPhrases are how upstreams word an over-long prompt: OpenAI and
// its compatibles, Anthropic, Gemini, and Groq.
var contextLengthPhrases = []string{"context length", "context_length", "context window", "prompt is too long", "too many tokens", "input token count", "reduce the length of the messages"}

func isContextLength(e *models.APIError) bool {
	if e.Code == "context_length_exceeded" || e.Code == "string_above_max_length" {
		return true
	}
	msg := strings.ToLower(e.Message)
	for _, p := range contextLengthPhrases {
		if strings.Contains(msg, p) {
			return true
		}
	}
	return false
}

// quotaPhrases are how a provider words a 429 that is an exhausted quota or
// balance rather than a rate limit.
var quotaPhrases = []string{"insufficient_quota", "exceeded your current quota", "insufficient credits", "credit balance is too low", "out of credits"}

func isQuotaExhausted(e *models.APIError) bool {
	if e.Code == "insufficient_quota" || e.Type == "insufficient_quota" {
		return true
	}
	msg := strings.ToLower(e.Message)
	for _, p := range quotaPhrases {
		if strings.Contains(msg, p) {
			return true
		}
	}
	return false
}

// Values of metadata.error_class on a provider failure the client gets.
const (
	ClientClassContextLength     = "context_length"
	ClientClassProviderCredits   = "provider_credits"
	ClientClassProviderAuth      = "provider_auth"
	ClientClassModelNotPermitted = "model_not_permitted"
)

// modelPolicyForbiddenCodes are upstream 403 codes/types that indicate a
// model-level or policy-level refusal rather than a bad API key.
var modelPolicyForbiddenCodes = map[string]bool{
	"model_not_allowed":                    true,
	"model_banned":                         true,
	"model_access_denied":                  true,
	"model_not_permitted":                  true,
	"model_disabled":                       true,
	"unsupported_country_region_territory": true,
	"moderation_blocked":                   true,
	"policy_violation":                     true,
	"data_policy":                          true,
}

// modelPolicyForbiddenPhrases are upstream 403 message substrings that indicate
// a specific model, plan or policy restriction while the provider API key itself may
// be valid for other models (e.g. OpenRouter "Model ... is banned", Vercel "Free tier
// users do not have access to this model").
var modelPolicyForbiddenPhrases = []string{
	"is banned",
	"model banned",
	"banned model",
	"model is not allowed",
	"model not allowed",
	"model is not permitted",
	"model not permitted",
	"model is disabled",
	"model disabled",
	"model is restricted",
	"model restricted",
	"does not have access to model",
	"do not have access to model",
	"no access to model",
	"not authorized to access model",
	"not authorized to use model",
	"not authorized to use this model",
	"not allowed to use this model",
	"account is not allowed to use",
	"country, region, or territory not supported",
	"unsupported region",
	"data policy",
	"zero data retention",
	"moderation",
	"access to this model",
	"access to the model",
	"access to the requested model",
	"access this model",
	"free tier",
	"free-tier",
	"free plan",
	"paid plan",
	"paid tier",
	"higher tier",
	"usage tier",
	"your plan",
	"current plan",
	"subscription plan",
	"your subscription does not",
	"not entitled",
	"entitlement",
}

// billingForbiddenCodes and billingForbiddenPhrases are how a provider words a 403
// about the money of the account, beside quotaPhrases. The key itself is good.
var billingForbiddenCodes = map[string]bool{
	"billing_error":              true,
	"billing_not_active":         true,
	"billing_hard_limit_reached": true,
	"insufficient_credits":       true,
	"insufficient_funds":         true,
	"insufficient_balance":       true,
	"payment_required":           true,
}

var billingForbiddenPhrases = []string{
	"billing",
	"credit balance",
	"credit card",
	"insufficient credit",
	"insufficient balance",
	"insufficient funds",
	"insufficient quota",
	"not enough credits",
	"no credits",
	"payment method",
	"payment required",
	"spending limit",
	"key limit exceeded",
}

// authCredentialPhrases identify credential/key rejections that must remain
// provider_auth even if other words appear.
var authCredentialPhrases = []string{
	"invalid api key",
	"invalid_api_key",
	"incorrect api key",
	"api key not valid",
	"api_key_invalid",
	"please pass a valid api key",
	"invalid auth",
	"authentication failed",
	"api key is revoked",
	"api key has been revoked",
	"api key expired",
	"api key is expired",
	"invalid subscription key",
}

// saysBadCredential reports whether e names the credential itself as the fault.
func saysBadCredential(e *models.APIError) bool {
	switch strings.ToLower(strings.TrimSpace(e.Code)) {
	case "invalid_api_key", "incorrect_api_key", "api_key_invalid":
		return true
	}
	msg := strings.ToLower(e.Message)
	return slices.ContainsFunc(authCredentialPhrases, func(p string) bool { return strings.Contains(msg, p) })
}

// IsBillingForbidden reports whether an upstream HTTP 403 error is about the account's
// credits or billing, as a 402 is, rather than a rejected provider API key.
func IsBillingForbidden(e *models.APIError) bool {
	if e == nil || saysBadCredential(e) {
		return false
	}
	if billingForbiddenCodes[strings.ToLower(strings.TrimSpace(e.Code))] ||
		billingForbiddenCodes[strings.ToLower(strings.TrimSpace(e.Type))] || isQuotaExhausted(e) {
		return true
	}
	msg := strings.ToLower(e.Message)
	return slices.ContainsFunc(billingForbiddenPhrases, func(p string) bool { return strings.Contains(msg, p) })
}

// IsModelOrPolicyRefusal reports whether err is a model-level or content/policy
// refusal (e.g. a banned/unpermitted model HTTP 403 or content filter refusal)
// that must be excluded from upstream provider health failure counts.
func IsModelOrPolicyRefusal(err error) bool {
	if err == nil {
		return false
	}
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) || apiErr == nil {
		return false
	}
	if apiErr.Code == "provider_model_not_permitted" {
		return true
	}
	status := apiErr.ProviderStatus
	if status == 0 {
		status = apiErr.UpstreamStatus
	}
	if status == 0 {
		status = apiErr.Status
	}
	if status == http.StatusForbidden && IsModelPolicyForbidden(apiErr) {
		return true
	}
	class, _ := ClassifyError(apiErr, status)
	return class == models.ErrClassPolicy || class == models.ErrClassContentFilter
}

// IsModelPolicyForbidden reports whether an upstream HTTP 403 error describes
// a model-level ban, account plan or model-access restriction, or policy/region block
// rather than an invalid or rejected provider API key.
func IsModelPolicyForbidden(e *models.APIError) bool {
	if e == nil || saysBadCredential(e) {
		return false
	}
	code := strings.ToLower(strings.TrimSpace(e.Code))
	errType := strings.ToLower(strings.TrimSpace(e.Type))
	msg := strings.ToLower(e.Message)
	if modelPolicyForbiddenCodes[code] || modelPolicyForbiddenCodes[errType] {
		return true
	}
	for _, p := range modelPolicyForbiddenPhrases {
		if strings.Contains(msg, p) {
			return true
		}
	}
	return false
}

// ClientErrorClass is the cause class a client is told for e, a provider's
// own failure answered with HTTP status: one of the ClientClass values, or ""
// for any other failure. It is ClassifyError's class, plus a provider 429
// that says its quota or credits are exhausted, which is not a rate limit.
func ClientErrorClass(e *models.APIError, status int) string {
	class, _ := ClassifyError(e, status)
	switch class {
	case models.ErrClassContextLength:
		return ClientClassContextLength
	case models.ErrClassInsufficientCredits:
		return ClientClassProviderCredits
	case models.ErrClassAuth:
		return ClientClassProviderAuth
	case models.ErrClassPolicy:
		if status == http.StatusForbidden && IsModelPolicyForbidden(e) {
			return ClientClassModelNotPermitted
		}
	case models.ErrClassRateLimited:
		if isQuotaExhausted(e) {
			return ClientClassProviderCredits
		}
	}
	return ""
}

func isContentFilter(e *models.APIError) bool {
	switch e.Code {
	case "content_filter", "content_policy_violation", "content_filtered":
		return true
	}
	msg := strings.ToLower(e.Message)
	return strings.Contains(msg, "content filter") || strings.Contains(msg, "content management policy")
}

var invalidModelCodes = map[string]bool{
	"invalid_model":        true,
	"model_not_found":      true,
	"unknown_model":        true,
	"model_decommissioned": true,
	"model_not_available":  true,
	"model_not_supported":  true,
	"unsupported_model":    true,
	"deprecated_model":     true,
}

var invalidModelPhrases = []string{
	"invalid model",
	"invalid_model",
	"unknown model",
	"unknown_model",
	"model not found",
	"model_not_found",
	"not a valid model",
	"model is not supported",
	"unsupported model",
	"no endpoints found",
}

func isInvalidModelError(e *models.APIError) bool {
	if e == nil || isContentFilter(e) || isContextLength(e) {
		return false
	}
	if invalidModelCodes[strings.ToLower(strings.TrimSpace(e.Code))] ||
		invalidModelCodes[strings.ToLower(strings.TrimSpace(e.Type))] {
		return true
	}
	if e.Param != nil && strings.EqualFold(strings.TrimSpace(*e.Param), "model") {
		return true
	}
	msg := strings.ToLower(e.Message)
	for _, phrase := range invalidModelPhrases {
		if strings.Contains(msg, phrase) {
			return true
		}
	}
	if strings.Contains(msg, "model") && (strings.Contains(msg, "does not exist") || strings.Contains(msg, "decommissioned")) {
		return true
	}
	return false
}

// modelGonePhrase is a sentence about the model itself that says it is not there. One
// about a file or a parameter only names the model further on. OpenRouter's sentence ends
// with the model; one about a feature or a policy goes on.
var modelGonePhrase = regexp.MustCompile(`^(the |this )?(requested )?model:?( \S+)? (does not exist|(has been|was|is) (deprecated|shut down|retired|decommissioned)|is no longer available)|^no endpoints found for \S+$`)

// IsModelGone reports whether e is a provider's answer that it does not have the
// model, or no longer. It is narrower than isInvalidModelError, which also takes a
// request that does not fit the model. The provider's code decides; its words count
// only when it sent no code of its own. A key, a rate or an access that is missing, or an
// organization that has to verify itself, says that the model is there.
func IsModelGone(e *models.APIError) bool {
	if e == nil || e.ProviderStatus < http.StatusBadRequest || e.ProviderStatus >= http.StatusInternalServerError ||
		isContentFilter(e) || isContextLength(e) {
		return false
	}
	switch e.ProviderStatus {
	case http.StatusUnauthorized, http.StatusForbidden, http.StatusRequestTimeout, http.StatusConflict, http.StatusTooManyRequests:
		return false
	}
	msg := strings.ToLower(strings.TrimSpace(e.Message))
	if e.ProviderStatus == http.StatusGone && (strings.Contains(msg, "model") || strings.Contains(msg, "deployment")) {
		return true // Azure's status for each model it has retired, whatever its code is
	}
	if strings.Contains(msg, "verif") {
		return false
	}
	switch code := strings.ToLower(strings.TrimSpace(e.Code)); {
	case code == "model_not_found" || code == "model_decommissioned" || code == "model_deprecated" || code == "deprecated_model":
		return true
	case code != "" && code != strconv.Itoa(e.ProviderStatus) && !strings.HasPrefix(code, "provider_"):
		return false
	}
	if e.Param != nil && *e.Param != "" && !strings.EqualFold(*e.Param, "model") {
		return false
	}
	return modelGonePhrase.MatchString(msg)
}

// IsContentModerationBlock reports whether e says that content moderation
// flagged the input: by its code or message, or by the provider's own mark.
func IsContentModerationBlock(e *models.APIError) bool {
	if e == nil {
		return false
	}
	switch strings.ToLower(strings.TrimSpace(e.Code)) {
	case "content_blocked", "moderation_blocked", "content_filter":
		return true
	}
	return e.ContentModerated || isContentFilter(e)
}

func isBadRequestAuthError(e *models.APIError) bool {
	if e == nil || isContentFilter(e) || isContextLength(e) {
		return false
	}
	switch strings.ToLower(strings.TrimSpace(e.Code)) {
	case "api_key_invalid", "invalid_api_key", "provider_auth_failed":
		return true
	}
	msg := strings.ToLower(e.Message)
	for _, phrase := range authCredentialPhrases {
		if strings.Contains(msg, phrase) {
			return true
		}
	}
	return false
}

// ShouldAutoFallback reports whether err should advance an auto-routed request
// to its next eligible candidate. Because auto chose the provider and model,
// provider-side failures (401/402/403 auth, billing, or model-access blocks,
// 404 missing model/endpoint, any answer that the model is gone (IsModelGone), 400
// invalid-model or API-key auth rejections, 429, 5xx, timeouts, network errors, and open circuits) fall back, while
// client cancellations, content-filter refusals, gateway refusals, and genuine
// client payload errors do not.
func ShouldAutoFallback(err error) bool {
	if LacksTool(err) {
		return true
	}
	if err == nil || DispatchRejection(err) != nil || IsGatewayToolRefusal(err) {
		return false
	}
	if IsCircuitOpen(err) || errors.Is(err, ErrCircuitOpen) || models.IsProviderBusy(err) || isProviderTimeout(err) {
		return true
	}
	var apiErr *models.APIError
	hasAPI := errors.As(err, &apiErr) && apiErr != nil
	if hasAPI && apiErr.IsLocalAdmission() && apiErr.Code == "circuit_open" {
		return true
	}
	if hasAPI && (apiErr.IsLocalAdmission() || apiErr.IsJSONBodyRefusal() || apiErr.Refusal != nil) {
		return false
	}
	if hasAPI && IsModelGone(apiErr) {
		return true
	}

	class, origin := ClassifyError(err, 0)
	switch class {
	case models.ErrClassCancelled, models.ErrClassContentFilter:
		return false
	case models.ErrClassRateLimited, models.ErrClassUpstream5xx, models.ErrClassTimeout, models.ErrClassNetwork, models.ErrClassCircuitOpen:
		return true
	case models.ErrClassAuth, models.ErrClassInsufficientCredits, models.ErrClassPolicy:
		return origin == models.OriginUpstream && !IsContentModerationBlock(apiErr)
	}
	if !hasAPI {
		return false
	}
	if apiErr.Status >= http.StatusInternalServerError || apiErr.FailoverAs502 {
		return true // a provider's 4xx that counts as a 502 moves on as one
	}
	status := apiErr.ProviderStatus
	if status == 0 {
		status = UpstreamStatus(apiErr)
	}
	if status == 0 {
		status = apiErr.Status
	}
	if status == http.StatusNotFound {
		return true
	}
	if status == http.StatusBadRequest {
		return isInvalidModelError(apiErr) || isBadRequestAuthError(apiErr)
	}
	return false
}

// AttemptReason is the reason (plan section 6.1) for an attempt made after
// prev failed: "" for a first attempt, and for a failure no reason names.
// After a skipped hop, the reason is the provider error before the skip.
func AttemptReason(prev error) string {
	if _, before, ok := SkippedHop(prev); ok {
		prev = before
	}
	if prev == nil {
		return models.ReasonNone
	}
	class, _ := ClassifyError(prev, 0)
	return ReasonOfClass(class)
}

// ReasonOfClass is the reason for an attempt made after a failure of class, "" when no
// reason names it.
func ReasonOfClass(class models.ErrorClass) string {
	switch class {
	case models.ErrClassRateLimited:
		return models.ReasonStatus429
	case models.ErrClassUpstream5xx:
		return models.ReasonStatus5xx
	case models.ErrClassTimeout:
		return models.ReasonTimeout
	case models.ErrClassNetwork:
		return models.ReasonNetwork
	case models.ErrClassCircuitOpen:
		return models.ReasonCircuitOpen
	case models.ErrClassContextLength:
		return models.ReasonContextLength
	case models.ErrClassContentFilter:
		return models.ReasonContentFilter
	default:
		return models.ReasonNone
	}
}

// AttemptResult is how an attempt that ended with err went: its outcome,
// error class and origin. ctx is the attempt's context: the provider adapters
// report an ended context as a gateway timeout, so when the attempt's error
// is a timeout or a transport failure and ctx has ended, ctx says whether the
// client cancelled or the gateway's deadline expired.
func AttemptResult(ctx context.Context, err error) (models.AttemptOutcome, models.ErrorClass, models.ErrorOrigin) {
	if err == nil {
		return models.OutcomeSuccess, "", ""
	}
	class, origin := ClassifyError(err, 0)
	if ctxErr := ctx.Err(); ctxErr != nil && (class == models.ErrClassTimeout || class == models.ErrClassNetwork) {
		class, origin = ClassifyError(ctxErr, 0)
	}
	switch {
	case IsHopSkipped(err):
		return models.OutcomeSkipped, class, origin
	case class == models.ErrClassCancelled:
		return models.OutcomeCancelled, class, origin
	case class == models.ErrClassTimeout:
		return models.OutcomeTimeout, class, origin
	case class == models.ErrClassCircuitOpen:
		return models.OutcomeCircuitOpen, class, origin
	default:
		return models.OutcomeError, class, origin
	}
}

// AttemptStatus is the HTTP status a failed attempt's error carries, 0 when
// it carries none. It is the upstream's own status when the adapter kept it
// in the error code (an unparsed 429 or 503 is reported as a 502), so the
// status agrees with the attempt's error class.
func AttemptStatus(err error) int {
	if IsHopSkipped(err) {
		return 0
	}
	var apiErr *models.APIError
	if errors.As(err, &apiErr) {
		if n, ok := StatusInCode(apiErr); ok && n > 0 {
			return n
		}
		return apiErr.Status
	}
	return 0
}

// attemptRedacted is what replaces a credential matched here in an attempt's
// error message; the shared patterns (privacy.CredentialPatterns) keep a
// key=value pair's name, so only its value becomes the marker. Credentials
// already redacted by URL redaction or provider error parsing keep REDACTED.
func attemptRedacted(string) string { return "[redacted]" }

// AttemptErrorMessage is err's message for an attempt record: credentials
// redacted (REDACTED from URL/provider redaction, [redacted] for credentials
// matched directly here), cut to MaxAttemptErrorMessage characters.
func AttemptErrorMessage(err error) string {
	if err == nil {
		return ""
	}
	msg := err.Error()
	var apiErr *models.APIError
	if !IsHopSkipped(err) && errors.As(err, &apiErr) && apiErr.Message != "" {
		msg = apiErr.Message
	}
	msg = privacy.RedactCredentials(msg, attemptRedacted)
	if utf8.RuneCountInString(msg) > MaxAttemptErrorMessage {
		runes := []rune(msg)
		msg = string(runes[:MaxAttemptErrorMessage])
	}
	return msg
}
