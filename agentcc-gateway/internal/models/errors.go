package models

import (
	"bytes"
	"encoding"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"reflect"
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
	// Metadata is the error's machine-readable detail, omitted when nil.
	Metadata any `json:"metadata,omitempty"`
	// Cause, Next and Refusal are written only on a refusal the gateway
	// made on purpose (APIError.Refusal): one sentence on what was refused
	// and why, one on what gets past it, and the refusal's kind and code.
	Cause   string   `json:"cause,omitempty"`
	Next    string   `json:"next,omitempty"`
	Refusal *Refusal `json:"refusal,omitempty"`
}

// APIError is an error that carries HTTP status and OpenAI error details.
type APIError struct {
	UpstreamHeaders http.Header `json:"-"`
	Status          int
	Type            string
	Code            string
	Message         string
	Param           *string
	// Metadata is written as error.metadata: the PaymentMeta of a payment
	// or limit refusal (error-402-v1).
	Metadata any
	// RetryAfterSec, when positive, is sent as the Retry-After header.
	RetryAfterSec int
	// Headers, when non-empty, are written onto the HTTP error response before
	// the status code by SetRetryAfter across every API dialect.
	Headers map[string]string `json:"-"`
	// UpstreamStatus is the HTTP status the error was made with, when that
	// is set: the openai and azure adapters put the provider's own status
	// here when they parse its JSON error (parseProviderError), and
	// ErrUpstreamProvider puts here the status it is given. That is the
	// provider's status on an adapter's raw-body and unreadable-response
	// paths and on the capability core's vendor 4xx, but a fixed 502 on
	// some of the gateway's own failures (the provider returned no stream
	// or closed it before any chunk, a provider or failover target is not
	// found, a speech dial got no answer, a gemini speech answer has no
	// audio the gateway can decode). It is 0 when the provider
	// never answered (ErrUpstreamProvider(0, ...)), on the gateway's other
	// errors, and also on the errors the anthropic, gemini, bedrock and
	// cohere adapters parse from a provider's JSON body and on the speech
	// relay's handshake refusals: those carry the provider's answer only in
	// Code (provider_<status>, or the provider's error type or RPC status),
	// from which routing's UpstreamStatus reads a status when this is 0.
	// Status is what the client gets (an upstream 5xx is a 502); retry,
	// circuit breaker and failover status lists match either one, the last
	// with exceptions (routing.MatchesFailoverStatus). Never written to the
	// client, except as x-agentcc-upstream-status when UpstreamStatusVisible
	// is set.
	UpstreamStatus int
	// ProviderStatus is the HTTP status of the provider's own error answer
	// that an adapter parsed into this error (the adapters' parse*Error);
	// 0 on every other error. It marks the error as the provider's, so the
	// answer the client gets can say which provider failed (the server's
	// providerFailure). Failover lists and auto routing read it before
	// UpstreamStatus; retry and circuit breaker lists never read it. Never
	// written to the client.
	ProviderStatus int
	// ProviderParam is the field of the request that the provider's error names, as an
	// adapter read it. Never written to the client.
	ProviderParam string `json:"-"`
	// DetailCode is error.details.error_code of an Anthropic error, by which its SDKs
	// know what to do next: send the whole conversation when a thread is not known.
	// It is written to a Messages client only.
	DetailCode string `json:"-"`
	// ContentModerated is set when the provider's error says, outside its
	// code and message, that its moderation flagged the input. Failover
	// reads it. Never written to the client.
	ContentModerated bool `json:"-"`
	// FailoverAs502 is set when an adapter read a provider's refusal from another
	// form than the error object of its API. The client gets the provider's 4xx,
	// and to failover it is also the 502 of an answer that nobody can read: another
	// provider or model may take the request. Retry and circuit breaker lists do
	// not read it. Never written to the client.
	FailoverAs502 bool `json:"-"`
	// SyntheticType/SyntheticCode mark adapter-filled defaults when the
	// provider omitted error.type or error.code in its JSON body.
	SyntheticType bool `json:"-"`
	SyntheticCode bool `json:"-"`
	// Provider is the ID of the provider whose answer this error is, set
	// where the gateway called that provider; "" when unknown. Never written
	// to the client.
	Provider string
	// ModelEnded is what the client is told when this answer of Provider says that the
	// model is gone, "" when no day of its vendor is past for the model that was called.
	ModelEnded string `json:"-"`
	// ProviderRejected is set only by an adapter reading a real provider error
	// response/envelope. UpstreamStatus alone also includes synthesized errors.
	ProviderRejected bool `json:"-"`
	// SynthesizedType and SynthesizedCode record that Type or Code was filled
	// in by an adapter as a default when the upstream error body omitted it,
	// so attributeProviderFailure does not emit them as metadata.provider_type
	// or metadata.provider_code.
	SynthesizedType bool `json:"-"`
	SynthesizedCode bool `json:"-"`
	// BillingEvidence is internal upstream evidence, not client error metadata.
	BillingEvidence *ProviderBillingEvidence `json:"-"`

	// RetryAfter, when set, is sent as the Retry-After header: an upstream's
	// own value, passed on so the caller waits as long as the vendor asked.
	// RetryAfterSec, the gateway's own value, wins when both are set.
	RetryAfter string

	// UpstreamStatusVisible sends UpstreamStatus to the client as
	// x-agentcc-upstream-status, so a caller can tell the gateway's refusal
	// from the vendor's. Only a decision vendor's answer sets it
	// (DecisionUpstreamError, DecisionInvalidResponse): every other
	// UpstreamStatus, which can be the gateway's own synthetic 502, stays
	// internal.
	UpstreamStatusVisible bool `json:"-"`

	// NotServed marks the answer that no provider the key may use serves the
	// model, as opposed to a restriction of the key itself. A connected
	// account for the model that only rests answers in its place.
	NotServed bool `json:"-"`

	// NotSent marks an error from before anything was sent to the provider, so it
	// says nothing about the provider's health. Set only by an adapter.
	NotSent bool `json:"-"`

	// WaitedForMemory marks the error of an answer that ended after the gateway had let
	// it wait for memory (answer.HasWaited). Set only by an adapter.
	WaitedForMemory bool `json:"-"`

	// Refusal, Cause and Next mark an error as the gateway's own refusal and
	// are written as error.refusal, error.cause and error.next. Set only by
	// the gateway's checks, never from a provider's answer.
	Refusal *Refusal `json:"-"`
	Cause   string   `json:"-"`
	Next    string   `json:"-"`

	// Set only by UpstreamRejection, never from the wire.
	upstreamRejection bool

	// Set only by the gateway's provider admission constructors, never from the wire.
	localAdmission bool

	// Set only by ErrToolRefusal, never from the wire.
	toolRefusal bool
	// lacksTool marks the error of ErrProviderLacksTool.
	lacksTool bool
	// streamEnded marks the error of ErrStreamEnded.
	streamEnded bool

	// Set only by ErrJSONBodyRefusal, never from the wire.
	jsonBodyRefusal bool

	// Per-process HMAC-SHA256 digests of adapter-removed provider keys.
	removedSecretFingerprints [][32]byte

	// Set only by MarkLimitRefusal, never from the wire.
	limitRefusal bool
	// Set only by InspectionRefusal, never from the wire.
	inspectionRefusal bool
}

// IsLocalAdmission distinguishes a routing refusal from an identically coded upstream error.
func (e *APIError) IsLocalAdmission() bool { return e.localAdmission }

// IsToolRefusal reports a 400 the gateway raised itself, before any upstream
// call, because the request's tool settings cannot be carried faithfully. An
// upstream error with the same code does not qualify.
func (e *APIError) IsToolRefusal() bool { return e.toolRefusal }

// LacksTool reports whether e is the error of ErrProviderLacksTool.
func (e *APIError) LacksTool() bool { return e != nil && e.lacksTool }

// StreamEnded reports whether e is the error of ErrStreamEnded.
func (e *APIError) StreamEnded() bool { return e != nil && e.streamEnded }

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
// ("provider_error: Bad Gateway"); any other error as itself, with
// credentials redacted: a transport failure names the URL it called, and a
// provider's parsed error body is not built by a redacting constructor.
// Every sink that records a request's error goes through this.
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

// ErrStreamEnded is the error of a stream that its provider ended by itself, and not
// with a complete answer. The caller is told so. What the call costs is worked out as for
// a stream that ended, not as for one that was cut on its way.
func ErrStreamEnded(message string) *APIError {
	err := ErrUpstreamProvider(http.StatusBadGateway, message)
	err.streamEnded = true
	return err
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

// ErrProviderLacksTool is ErrToolRefusal for a kind of tool that this one provider does
// not have. Another one may have it, so the request moves on to the next model or target,
// and the caller reads this error only when there is none.
func ErrProviderLacksTool(code, message string) *APIError {
	err := ErrToolRefusal(code, message)
	err.lacksTool = true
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

// ErrUpstreamProvider is a provider's failure the gateway answers as a 502:
// status is the provider's own HTTP status (0 when it never answered), kept
// in the code ("provider_<status>") and as UpstreamStatus. Some of the
// gateway's own failures pass a fixed 502 instead (see UpstreamStatus).
func ErrUpstreamProvider(status int, message string) *APIError {
	e := newAPIError(http.StatusBadGateway, ErrTypeUpstream, fmt.Sprintf("provider_%d", status), message)
	e.UpstreamStatus = status
	return e
}

func ErrGatewayTimeout(message string) *APIError {
	return newAPIError(http.StatusGatewayTimeout, ErrTypeGatewayTimeout, "gateway_timeout", message)
}

func ErrGuardrailBlocked(code, message string) *APIError {
	return newAPIError(http.StatusForbidden, ErrTypeGuardrail, code, message)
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

// NotSent reports whether err is an adapter's error from before it sent anything
// (APIError.NotSent).
func NotSent(err error) bool {
	var apiErr *APIError
	return errors.As(err, &apiErr) && apiErr.NotSent
}

// NotTheProviders reports whether err says nothing about the provider: it got nothing
// (NotSent), or the gateway let its answer wait (WaitedForMemory). A failure that the
// provider itself answered counts all the same.
func NotTheProviders(err error) bool {
	var apiErr *APIError
	return errors.As(err, &apiErr) && (apiErr.NotSent || apiErr.WaitedForMemory && !ProviderFailureAnswer(err))
}

// IsGatewayRateLimit reports whether err is a local rate-limit refusal raised
// by the gateway itself (never an upstream provider's 429).
func IsGatewayRateLimit(err error) bool {
	var apiErr *APIError
	return errors.As(err, &apiErr) && apiErr != nil &&
		apiErr.Status == http.StatusTooManyRequests &&
		apiErr.UpstreamStatus == 0 &&
		apiErr.Headers != nil &&
		apiErr.Headers["x-agentcc-ratelimit-scope"] != ""
}

// BearerChallenge is the WWW-Authenticate challenge on every 401 the gateway
// writes. RFC 7235 requires a challenge on a 401, and MCP clients read it to
// learn that the endpoint wants a bearer token.
const BearerChallenge = `Bearer realm="agentcc-gateway"`

// CodeGuardrailUnavailable is the code of ErrGuardrailUnavailable.
const CodeGuardrailUnavailable = "guardrail_unavailable"

// ErrGuardrailUnavailable distinguishes execution failures from content decisions.
func ErrGuardrailUnavailable(message string) *APIError {
	return newAPIError(http.StatusServiceUnavailable, "guardrail", CodeGuardrailUnavailable, message)
}

// WriteError writes an OpenAI-compatible error JSON response. A 401 carries
// BearerChallenge unless the caller set a challenge of its own.
//
// The message is redacted here as well as at construction. Most of this
// package's errors are built by the constructors above, but many sites build
// an APIError directly — a provider parsing an upstream error body, for one —
// and those never pass through newAPIError. Redacting at the boundary every
// response leaves through needs no site to remember. The type, the code and
// the metadata's strings are redacted the same way: a provider's error answer
// supplies them as well, as provider_type and provider_code too. The message,
// the type, the code and a refusal's cause and next step also lose every value
// registered with AddConfigSecrets (RedactForCaller), so an upstream error
// that quotes one reaches the caller without it on every route.
func WriteError(w http.ResponseWriter, err *APIError) {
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
			Message:  RedactForCaller(err.Message),
			Type:     RedactForCaller(err.Type),
			Code:     RedactForCaller(err.Code),
			Param:    RedactParam(err.Param),
			Metadata: RedactErrorMetadata(err.Metadata),
		},
	}
	if err.Refusal != nil {
		refusal := *err.Refusal
		resp.Error.Refusal = &refusal
		resp.Error.Cause = RedactForCaller(err.Cause)
		resp.Error.Next = RedactForCaller(err.Next)
	}
	SetRetryAfter(w, err)
	w.Header().Set("Content-Type", "application/json")
	if err.Status == http.StatusUnauthorized && w.Header().Get("WWW-Authenticate") == "" {
		w.Header().Set("WWW-Authenticate", BearerChallenge)
	}
	if err.UpstreamStatusVisible && err.UpstreamStatus > 0 {
		w.Header().Set("x-agentcc-upstream-status", strconv.Itoa(err.UpstreamStatus))
	}
	w.WriteHeader(err.Status)
	json.NewEncoder(w).Encode(resp)
}

// RedactParam is an error's param as a client may see it, with its URL
// credentials and registered secrets removed: a provider's param is relayed
// as the provider wrote it, next to its metadata. A param with no credential,
// or none, is returned itself; the caller's string is never modified.
func RedactParam(param *string) *string {
	if param == nil {
		return nil
	}
	if r := RedactForCaller(*param); r != *param {
		return &r
	}
	return param
}

// maxErrorMetadataDepth bounds how deep RedactErrorMetadata walks an error's
// metadata. The gateway's own metadata is a level or two deep, and a
// provider's error detail a few more; anything deeper is not read at all, so
// a credential below the bound can never be written unread.
const maxErrorMetadataDepth = 32

// errMetadataUnreadable is why a metadata value cannot be walked safely: it
// does not encode as JSON, it holds a cycle, or it is nested deeper than
// maxErrorMetadataDepth.
var errMetadataUnreadable = errors.New("error metadata cannot be read safely")

// metadataRef identifies a map or slice on the walk's current path, so a
// value that holds itself is seen as a cycle. A slice is identified by its
// first element and its length, as encoding/json identifies it.
type metadataRef struct {
	ptr  uintptr
	len  int
	kind reflect.Kind
}

// RedactErrorMetadata is an error's metadata as a client may see it: every
// string the client would read in it, however deep, with its URL credentials
// and every value registered with AddConfigSecrets removed (RedactForCaller).
// A provider's error type and code reach the metadata (provider_type,
// provider_code) as the provider wrote them, a provider's error detail can be
// relayed whole, and a provider can echo the URL it was called with, key and
// all, or quote a configured credential, in any of it.
//
// What a client sees of the metadata is its JSON encoding, so that is what is
// read. Metadata built of strings, numbers, booleans, map[string]any,
// []any, map[string]string and []string is walked as it is. Any other value
// (a struct, a pointer, a typed map or slice, json.RawMessage, a type with
// its own MarshalJSON or MarshalText) is encoded as JSON and decoded again,
// numbers kept as written, and the decoded tree is walked in its place. When
// a string in it had a credential, that redacted tree is returned instead of
// the value: it encodes to the same JSON but for the credential, though a
// struct's fields may then be written in key order.
//
// A byte slice is written as base64, which a client can decode, so its text
// is read too. A []byte walked as it is has its text redacted and is still
// written as base64; a byte slice inside a value read through its JSON
// encoding cannot be redacted there, so when one holds a credential the whole
// metadata is replaced by the placeholder.
//
// Metadata that cannot be read safely is replaced as a whole by the redaction
// placeholder rather than written unread: a value JSON cannot encode (a
// channel or a func, or a MarshalJSON that fails), a cycle, or nesting deeper
// than maxErrorMetadataDepth. Map keys are written as they are; only values
// are redacted.
//
// Metadata with no credential in it, and nil, is returned itself, and the
// caller's metadata is never modified: a map or slice with a credential in it
// is copied before its redacted value is set.
func RedactErrorMetadata(metadata any) any {
	if metadata == nil {
		return nil
	}
	out, changed, err := redactMetadataValue(metadata, 0, map[metadataRef]bool{})
	if err != nil {
		return redacted
	}
	if changed {
		return out
	}
	return metadata
}

// redactMetadataValue redacts v, found depth levels into an error's
// metadata, and reports whether anything in it changed. path holds the maps
// and slices v sits inside. A value that needs no change is returned itself.
func redactMetadataValue(v any, depth int, path map[metadataRef]bool) (any, bool, error) {
	if depth > maxErrorMetadataDepth {
		return nil, false, errMetadataUnreadable
	}
	switch val := v.(type) {
	case nil, bool, json.Number, int, int8, int16, int32, int64,
		uint, uint8, uint16, uint32, uint64, float32, float64:
		return v, false, nil
	case string:
		if r := RedactForCaller(val); r != val {
			return r, true, nil
		}
		return v, false, nil
	case []byte:
		// JSON writes a byte slice as base64, which hides a credential from
		// a walk of the encoding but not from a client that decodes it. Its
		// text is redacted instead, and it is still written as base64.
		if r := RedactForCaller(string(val)); r != string(val) {
			return []byte(r), true, nil
		}
		return v, false, nil
	case map[string]string:
		// Its values are strings, so it can hold neither a cycle nor more
		// depth.
		var out map[string]string
		for k, s := range val {
			if r := RedactForCaller(s); r != s {
				if out == nil {
					out = make(map[string]string, len(val))
					for k2, v2 := range val {
						out[k2] = v2
					}
				}
				out[k] = r
			}
		}
		if out != nil {
			return out, true, nil
		}
		return v, false, nil
	case []string:
		var out []string
		for i, s := range val {
			if r := RedactForCaller(s); r != s {
				if out == nil {
					out = append([]string(nil), val...)
				}
				out[i] = r
			}
		}
		if out != nil {
			return out, true, nil
		}
		return v, false, nil
	case map[string]any:
		if len(val) == 0 {
			return v, false, nil
		}
		ref := metadataRef{ptr: reflect.ValueOf(val).Pointer(), kind: reflect.Map}
		if path[ref] {
			return nil, false, errMetadataUnreadable
		}
		path[ref] = true
		defer delete(path, ref)
		var out map[string]any
		for k, e := range val {
			r, changed, err := redactMetadataValue(e, depth+1, path)
			if err != nil {
				return nil, false, err
			}
			if changed {
				if out == nil {
					out = make(map[string]any, len(val))
					for k2, v2 := range val {
						out[k2] = v2
					}
				}
				out[k] = r
			}
		}
		if out != nil {
			return out, true, nil
		}
		return v, false, nil
	case []any:
		if len(val) == 0 {
			return v, false, nil
		}
		ref := metadataRef{ptr: reflect.ValueOf(val).Pointer(), len: len(val), kind: reflect.Slice}
		if path[ref] {
			return nil, false, errMetadataUnreadable
		}
		path[ref] = true
		defer delete(path, ref)
		var out []any
		for i, e := range val {
			r, changed, err := redactMetadataValue(e, depth+1, path)
			if err != nil {
				return nil, false, err
			}
			if changed {
				if out == nil {
					out = append([]any(nil), val...)
				}
				out[i] = r
			}
		}
		if out != nil {
			return out, true, nil
		}
		return v, false, nil
	default:
		return redactEncodedMetadata(v, depth, path)
	}
}

// redactEncodedMetadata redacts a metadata value of any other type through
// its JSON encoding, which is what the client is written. encoding/json fails
// on a value it cannot encode and on a cycle through pointers, maps or
// slices, and either makes the whole metadata unreadable. The decoded tree
// holds no cycle and is walked from the value's own depth, so the depth bound
// counts its levels too.
//
// A byte slice in the value is encoded as base64, which the walk of the
// encoding cannot read, so the value's byte slices are read first: when one
// holds a credential, the whole metadata is unreadable.
func redactEncodedMetadata(v any, depth int, path map[metadataRef]bool) (any, bool, error) {
	held, err := metadataBytesHoldCredential(reflect.ValueOf(v), depth, map[metadataRef]bool{})
	if err != nil || held {
		return nil, false, errMetadataUnreadable
	}
	raw, err := json.Marshal(v)
	if err != nil {
		return nil, false, errMetadataUnreadable
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	var tree any
	if err := dec.Decode(&tree); err != nil {
		return nil, false, errMetadataUnreadable
	}
	out, changed, err := redactMetadataValue(tree, depth, path)
	if err != nil {
		return nil, false, err
	}
	if changed {
		return out, true, nil
	}
	switch v.(type) {
	case json.RawMessage, *json.RawMessage:
		return out, false, nil
	}
	if t := reflect.TypeOf(v); t != nil && (t.Implements(jsonMarshalerType) || t.Implements(textMarshalerType)) {
		return out, true, nil
	}
	return out, false, nil
}

var (
	jsonMarshalerType = reflect.TypeFor[json.Marshaler]()
	textMarshalerType = reflect.TypeFor[encoding.TextMarshaler]()
)

// metadataBytesHoldCredential reports whether a byte slice that encoding/json
// would write as base64 in rv holds a credential (RedactForCaller changes
// its text). It goes where encoding/json goes: not into a value that writes
// its own encoding with MarshalJSON or MarshalText (that encoding is walked
// afterwards), nor into unexported or "-" struct fields. depth counts the
// JSON levels rv sits at, and nesting deeper than maxErrorMetadataDepth is an
// error, as it is for the walk. seen holds the pointers, maps and slices
// already read, so a value reached twice, or through a cycle, is read once;
// encoding/json rejects the cycle itself.
func metadataBytesHoldCredential(rv reflect.Value, depth int, seen map[metadataRef]bool) (bool, error) {
	if depth > maxErrorMetadataDepth {
		return false, errMetadataUnreadable
	}
	if !rv.IsValid() {
		return false, nil
	}
	if t := rv.Type(); t.Implements(jsonMarshalerType) || t.Implements(textMarshalerType) {
		return false, nil
	}
	if rv.CanAddr() {
		if pt := reflect.PointerTo(rv.Type()); pt.Implements(jsonMarshalerType) || pt.Implements(textMarshalerType) {
			return false, nil
		}
	}
	switch rv.Kind() {
	case reflect.Interface:
		if rv.IsNil() {
			return false, nil
		}
		return metadataBytesHoldCredential(rv.Elem(), depth, seen)
	case reflect.Pointer:
		if rv.IsNil() {
			return false, nil
		}
		ref := metadataRef{ptr: rv.Pointer(), kind: reflect.Pointer}
		if seen[ref] {
			return false, nil
		}
		seen[ref] = true
		return metadataBytesHoldCredential(rv.Elem(), depth, seen)
	case reflect.Slice:
		if rv.IsNil() {
			return false, nil
		}
		if rv.Type().Elem().Kind() == reflect.Uint8 {
			text := string(rv.Bytes())
			return RedactForCaller(text) != text, nil
		}
		ref := metadataRef{ptr: rv.Pointer(), len: rv.Len(), kind: reflect.Slice}
		if seen[ref] {
			return false, nil
		}
		seen[ref] = true
		return metadataElemsHoldCredential(rv, depth, seen)
	case reflect.Array:
		return metadataElemsHoldCredential(rv, depth, seen)
	case reflect.Map:
		if rv.IsNil() {
			return false, nil
		}
		ref := metadataRef{ptr: rv.Pointer(), kind: reflect.Map}
		if seen[ref] {
			return false, nil
		}
		seen[ref] = true
		// Map keys are written as they are, and a byte slice cannot be one.
		iter := rv.MapRange()
		for iter.Next() {
			if held, err := metadataBytesHoldCredential(iter.Value(), depth+1, seen); err != nil || held {
				return held, err
			}
		}
	case reflect.Struct:
		t := rv.Type()
		for i := 0; i < t.NumField(); i++ {
			f := t.Field(i)
			if (!f.IsExported() && !f.Anonymous) || f.Tag.Get("json") == "-" {
				continue
			}
			// An embedded struct's fields are written at its own level.
			next := depth + 1
			if f.Anonymous {
				next = depth
			}
			if held, err := metadataBytesHoldCredential(rv.Field(i), next, seen); err != nil || held {
				return held, err
			}
		}
	}
	return false, nil
}

// metadataElemsHoldCredential is metadataBytesHoldCredential over the
// elements of a slice or an array, one JSON level below it.
func metadataElemsHoldCredential(rv reflect.Value, depth int, seen map[metadataRef]bool) (bool, error) {
	for i := 0; i < rv.Len(); i++ {
		if held, err := metadataBytesHoldCredential(rv.Index(i), depth+1, seen); err != nil || held {
			return held, err
		}
	}
	return false, nil
}

// SetRetryAfter sets err's Retry-After header when it has one. Every writer
// of an APIError calls it before writing the status, whatever the dialect of
// the body.
func SetRetryAfter(w http.ResponseWriter, err *APIError) {
	if err == nil {
		return
	}
	for k, v := range err.Headers {
		if k != "" && v != "" {
			w.Header().Set(k, v)
		}
	}
	switch {
	case err.RetryAfterSec > 0:
		w.Header().Set("Retry-After", strconv.Itoa(err.RetryAfterSec))
	case err.RetryAfter != "":
		w.Header().Set("Retry-After", err.RetryAfter)
	}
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
	slog.Warn("internal error sanitized for client", "error", RedactCredentials(err.Error()))
	WriteError(w, ErrInternal("internal server error"))
}
