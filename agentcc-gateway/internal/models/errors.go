package models

import (
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"strconv"
)

// Error types matching OpenAI's error format.
const (
	ErrTypeInvalidRequest = "invalid_request_error"
	ErrTypeAuthentication = "authentication_error"
	ErrTypePermission     = "permission_error"
	ErrTypeNotFound       = "not_found"
	ErrTypeTimeout        = "timeout_error"
	ErrTypeRateLimit      = "rate_limit_error"
	ErrTypeGuardrail      = "guardrail_error"
	ErrTypeServer         = "server_error"
	ErrTypeUpstream       = "upstream_error"
	ErrTypeGatewayTimeout = "gateway_timeout"
)

// ErrorResponse is the OpenAI-compatible error response body.
type ErrorResponse struct {
	Error ErrorDetail `json:"error"`
}

type ErrorDetail struct {
	Message string  `json:"message"`
	Type    string  `json:"type"`
	Param   *string `json:"param"`
	Code    string  `json:"code"`
}

// APIError is an error that carries HTTP status and OpenAI error details.
type APIError struct {
	Status  int
	Type    string
	Code    string
	Message string
	Param   *string

	// RetryAfter, when set, is sent as the Retry-After header: an upstream's
	// own value, passed on so the caller waits as long as the vendor asked.
	RetryAfter string

	// RetryAfterSec, when positive, is sent as the Retry-After header.
	// When both RetryAfterSec and RetryAfter are set, RetryAfterSec wins.
	RetryAfterSec int

	// UpstreamStatus, when set, is the status the upstream answered with,
	// sent as x-agentcc-upstream-status so a caller can tell the gateway's
	// refusal from the vendor's.
	UpstreamStatus int

	// Set only by UpstreamRejection, never from the wire.
	upstreamRejection bool

	// Set only by the gateway's provider admission constructors, never from the wire.
	localAdmission bool

	// Set only by ErrToolRefusal, never from the wire.
	toolRefusal bool

	// Set only by ErrJSONBodyRefusal, never from the wire.
	jsonBodyRefusal bool
}

// IsLocalAdmission distinguishes a routing refusal from an identically coded upstream error.
func (e *APIError) IsLocalAdmission() bool { return e.localAdmission }

// IsToolRefusal reports a 400 the gateway raised itself, before any upstream
// call, because the request's tool settings cannot be carried faithfully. An
// upstream error with the same code does not qualify.
func (e *APIError) IsToolRefusal() bool { return e.toolRefusal }

// IsJSONBodyRefusal reports a 400 the gateway raised itself, before reading the
// request body for anything else, because the body is not one well-formed JSON
// value with each key named once per object. An upstream error with the same
// code does not qualify.
func (e *APIError) IsJSONBodyRefusal() bool { return e.jsonBodyRefusal }

func (e *APIError) Error() string {
	return fmt.Sprintf("%s: %s", e.Code, e.Message)
}

// ErrorTypeAttr identifies a failure in a warning without formatting its message.
func ErrorTypeAttr(err error) slog.Attr {
	return slog.String("error_type", fmt.Sprintf("%T", err))
}

// LoggedError is the text a log, span or audit event records for err. A
// decision vendor's error text can quote the content being judged back, so a
// decision call's API error is recorded as its code and status only
// ("provider_error: Bad Gateway"); any other error as its text with
// credentials removed: secrets, the provider credentials the request used,
// and anything shaped like a provider key (see RedactSecrets). Every sink that
// records a request's error goes through this, usually as
// RequestContext.LoggedError.
func LoggedError(endpointType string, err error, secrets ...string) string {
	if err == nil {
		return ""
	}
	var apiErr *APIError
	if endpointType == "decision" && errors.As(err, &apiErr) {
		return apiErr.Code + ": " + http.StatusText(apiErr.Status)
	}
	return RedactSecrets(err.Error(), secrets...)
}

// Common error constructors.
//
// Every one goes through newAPIError, so no message reaches a caller, a
// request log or an operator's log with a credential still in it. See
// RedactForCaller.

func newAPIError(status int, errType, code, message string) *APIError {
	return &APIError{Status: status, Type: errType, Code: code, Message: RedactForCaller(message)}
}

func ErrBadRequest(code, message string) *APIError {
	return newAPIError(http.StatusBadRequest, ErrTypeInvalidRequest, code, message)
}

// ErrToolRefusal is a 400 the gateway raises itself when it cannot carry the
// request's tool settings faithfully (tool_choice, allowed callers, parallel
// calls, unsupported tool types). Another target or model would not make the
// request valid, and one that ignored the setting would answer 200 and hide
// the refusal, so retry and failover skip it. The message must not echo request content.
func ErrToolRefusal(code, message string) *APIError {
	err := ErrBadRequest(code, message)
	err.toolRefusal = true
	return err
}

// ErrJSONBodyRefusal is a 400 the gateway raises itself when a request body is
// not one well-formed JSON value, nests too deeply, or repeats a key within an
// object. It is raised before any model lookup or upstream call. The message
// may name where in the body the problem is, as a path of keys and array
// indexes, but never a value from the body, so a release boundary can pass it on.
func ErrJSONBodyRefusal(code, message string) *APIError {
	err := ErrBadRequest(code, message)
	err.jsonBodyRefusal = true
	return err
}

func ErrUnauthorized(message string) *APIError {
	return newAPIError(http.StatusUnauthorized, ErrTypeAuthentication, "invalid_api_key", message)
}

func ErrForbidden(message string) *APIError {
	return newAPIError(http.StatusForbidden, ErrTypePermission, "permission_denied", message)
}

func ErrNotFound(code, message string) *APIError {
	return newAPIError(http.StatusNotFound, ErrTypeNotFound, code, message)
}

func ErrRequestTimeout(message string) *APIError {
	return newAPIError(http.StatusRequestTimeout, ErrTypeTimeout, "request_timeout", message)
}

func ErrTooManyRequests(message string) *APIError {
	return newAPIError(http.StatusTooManyRequests, ErrTypeRateLimit, "rate_limit_exceeded", message)
}

func ErrServiceUnavailable(message string) *APIError {
	return newAPIError(http.StatusServiceUnavailable, ErrTypeServer, "all_providers_unavailable", message)
}

// ErrProviderCircuitOpen reports a local circuit breaker's refusal to dispatch.
func ErrProviderCircuitOpen() *APIError {
	err := newAPIError(http.StatusServiceUnavailable, ErrTypeServer, "circuit_open", "Provider circuit is open or at its probe limit")
	err.localAdmission = true
	return err
}

// ErrProvidersUnavailable reports that local selection exhausted the available providers.
func ErrProvidersUnavailable(message string) *APIError {
	err := ErrServiceUnavailable(message)
	err.localAdmission = true
	return err
}

func ErrInternal(message string) *APIError {
	return newAPIError(http.StatusInternalServerError, ErrTypeServer, "internal_error", message)
}

func ErrUpstreamProvider(status int, message string) *APIError {
	return newAPIError(http.StatusBadGateway, ErrTypeUpstream, fmt.Sprintf("provider_%d", status), message)
}

func ErrGatewayTimeout(message string) *APIError {
	return newAPIError(http.StatusGatewayTimeout, ErrTypeGatewayTimeout, "gateway_timeout", message)
}

func ErrGuardrailBlocked(code, message string) *APIError {
	return newAPIError(http.StatusForbidden, ErrTypeGuardrail, code, message)
}

// ErrGuardrailUnavailable distinguishes execution failures from content decisions.
func ErrGuardrailUnavailable(message string) *APIError {
	return newAPIError(http.StatusServiceUnavailable, "guardrail", "guardrail_unavailable", message)
}

// ErrGuardrailMisconfigured is ErrGuardrailUnavailable for a check that cannot
// run because of its own configuration. It fails closed with the same status.
func ErrGuardrailMisconfigured(message string) *APIError {
	return newAPIError(http.StatusServiceUnavailable, "guardrail", "guardrail_misconfigured", message)
}

// CodeProviderBusy is the code of the 503 the gateway answers when every
// upstream slot of a provider entry (its max_concurrent) stayed in use for the
// entry's queue wait (queue_timeout). Nothing was sent upstream.
const CodeProviderBusy = "provider_busy"

// ProviderBusyRetryAfterSec is the Retry-After of a provider_busy refusal: a
// slot frees as soon as any call on the entry ends, so the wait is short.
const ProviderBusyRetryAfterSec = 1

// ErrProviderBusy is the refusal of a call that found no free upstream slot on
// provider entry within its queue wait. The message names the entry and
// carries no request or configuration value; the code is repeated in it so
// the Anthropic and Google dialects, whose bodies have no code field, still
// show it.
func ErrProviderBusy(entry string) *APIError {
	e := newAPIError(http.StatusServiceUnavailable, ErrTypeServer, CodeProviderBusy,
		fmt.Sprintf("%s: provider entry %q has no free upstream slot; the request was not sent upstream, retry after the Retry-After interval", CodeProviderBusy, entry))
	e.RetryAfterSec = ProviderBusyRetryAfterSec
	return e
}

// IsProviderBusy reports whether err is a provider_busy refusal the gateway
// made (ErrProviderBusy): a call that was never dispatched.
func IsProviderBusy(err error) bool {
	var apiErr *APIError
	return errors.As(err, &apiErr) && apiErr.Code == CodeProviderBusy &&
		apiErr.Status == http.StatusServiceUnavailable && apiErr.UpstreamStatus == 0
}

// WriteError writes an OpenAI-compatible error JSON response.
//
// The message is redacted here as well as at construction. Most of this
// package's errors are built by the constructors above, but 78 sites build an
// APIError directly — a provider parsing an upstream error body, for one — and
// those never pass through newAPIError. Redacting at the boundary every
// response leaves through needs no site to remember.
func WriteError(w http.ResponseWriter, err *APIError) {
	// Explicitly notify a guarded release boundary. It may replace an upstream
	// error (which can quote uninspected content) with a safe terminal envelope.
	// A raw WriteHeader(4xx/5xx) must never grant the same exemption.
	if guarded, ok := w.(interface{ GuardrailError(*APIError) *APIError }); ok {
		err = guarded.GuardrailError(err)
	}
	// A post-stage refusal must not replay the already completed provider call.
	if err.Code == "guardrail_unavailable" || err.Code == "guardrail_misconfigured" {
		w.Header().Set("x-should-retry", "false")
	}
	if err.Type == ErrTypeGuardrail {
		w.Header().Set("x-agentcc-guardrail-triggered", "true")
	}
	resp := ErrorResponse{
		Error: ErrorDetail{
			Message: RedactForCaller(err.Message),
			Type:    err.Type,
			Code:    err.Code,
			Param:   err.Param,
		},
	}
	w.Header().Set("Content-Type", "application/json")
	switch {
	case err.RetryAfterSec > 0:
		w.Header().Set("Retry-After", strconv.Itoa(err.RetryAfterSec))
	case err.RetryAfter != "":
		w.Header().Set("Retry-After", err.RetryAfter)
	}
	if err.UpstreamStatus > 0 {
		w.Header().Set("x-agentcc-upstream-status", strconv.Itoa(err.UpstreamStatus))
	}
	w.WriteHeader(err.Status)
	json.NewEncoder(w).Encode(resp)
}

// WriteErrorFromError writes an error response from a generic error.
// Uses errors.As for interface satisfaction and sanitizes non-APIError types
// to avoid leaking internal Go error details to clients.
func WriteErrorFromError(w http.ResponseWriter, err error) {
	var apiErr *APIError
	if errors.As(err, &apiErr) {
		WriteError(w, apiErr)
		return
	}
	// Log the real error server-side, return a generic message to the client.
	slog.Warn("internal error sanitized for client", "error", RedactSecrets(err.Error()))
	WriteError(w, ErrInternal("internal server error"))
}
