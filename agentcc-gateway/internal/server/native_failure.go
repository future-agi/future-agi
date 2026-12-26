package server

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/anthropicfmt"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// nativeStreamProviderFailure gives an error-returning native handshake the
// same status-based client code as a native status/body response. The upstream
// code stays in metadata; gateway errors are not reclassified.
func nativeStreamProviderFailure(rc *models.RequestContext, err error) error {
	var original *models.APIError
	out := providerFailure(rc, err)
	if errors.As(err, &original) && original.ProviderStatus > 0 {
		if attributed, ok := out.(*models.APIError); ok && attributed.Code != codeProviderAuthFailed {
			attributed.Code = fmt.Sprintf("provider_%d", original.ProviderStatus)
		}
	}
	return out
}

// nativeProviderFailure normalizes a native HTTP error whose adapter returned
// a status/body and nil error. Call only at the final writer: the pipeline,
// usage accounting, retries and logs retain the original upstream outcome.
// Successful responses remain byte-for-byte passthroughs.
func nativeProviderFailure(rc *models.RequestContext, status int, body []byte, headers ...http.Header) *models.APIError {
	if status < 400 {
		return nil
	}
	return nativeStatusFailure(rc, status, body, headers...)
}

// nativeStreamOpenFailure is the provider's failure for a native stream whose
// upstream answered its open with status, 300 or above, and body: the one
// withheldNativeFailure gives, with the fixed message in place of a body that
// quotes a credential, and for a redirect whose body quotes none, the one
// nativeStatusFailure gives, with that status and the code made from it. It is
// never nil, so a handler answers with it rather than starting a stream.
func nativeStreamOpenFailure(rc *models.RequestContext, status int, body []byte) *models.APIError {
	if failure := withheldNativeFailure(rc, status, body); failure != nil {
		return failure
	}
	return nativeStatusFailure(rc, status, body)
}

// nativeStatusFailure is the provider's failure for an upstream answer with
// status and body, whatever status is: nativeProviderFailure for an error
// status, and the same status, type and code for any other a caller does not
// pass on as it came. headers are the answer's, where the adapter hands them on:
// the caller is told to wait as long as the provider asks.
func nativeStatusFailure(rc *models.RequestContext, status int, body []byte, headers ...http.Header) *models.APIError {
	secrets := rc.ProviderSecrets()
	e := &models.APIError{Status: status, ProviderStatus: status, Message: nativeErrorMessage(body, secrets...), DetailCode: anthropicfmt.DetailCode(body)}
	for _, h := range headers {
		e.RetryAfter = h.Get("Retry-After")
	}
	var envelope struct {
		Error struct {
			Type   string          `json:"type"`
			Status string          `json:"status"`
			Code   json.RawMessage `json:"code"`
		} `json:"error"`
	}
	if json.Unmarshal(body, &envelope) == nil {
		e.Type = envelope.Error.Type
		if e.Type == "" {
			e.Type = envelope.Error.Status // Google's RPC status is its error type.
		}
		// Google uses a numeric code; it is already represented by status.
		_ = json.Unmarshal(envelope.Error.Code, &e.Code)
		e.Type = redactNativeErrorText(e.Type, secrets...)
		e.Code = redactNativeErrorText(e.Code, secrets...)
	}
	out := attributeProviderFailure(e, rc.Provider, credentialOwner(rc))
	if status != 401 && status != 403 {
		// Native clients get one stable code even if the upstream uses a
		// vendor-specific string. The original stays in provider_code.
		out.Code = fmt.Sprintf("provider_%d", status)
	}
	sayModelEnded(rc, e, rc.Provider, out)
	return out
}
