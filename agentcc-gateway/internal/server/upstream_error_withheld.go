package server

import (
	"errors"
	"log/slog"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// upstreamErrorWithheld is the message a caller gets, in its route's own error
// format, in place of an upstream error that withholdUpstreamError or
// withheldProviderError holds back. In place of a body, the answer has the
// upstream's status; in place of a provider's error, the status, type and
// code that error has. Nothing else from the upstream's text is sent.
const upstreamErrorWithheld = "The provider returned an error whose details are not shown."

// withholdUpstreamError reports whether an upstream error body a handler would
// relay as it came must not reach the caller: it quotes a credential
// registered with models.AddConfigSecrets, or one of the provider credentials
// recorded for this request, such as the org's own provider key, as supplied
// or JSON-escaped. When it does, the operator log records the request id, the
// route and the upstream status, and nothing of the body.
func withholdUpstreamError(rc *models.RequestContext, statusCode int, body []byte) bool {
	if !rc.ContainsSecret(body) {
		return false
	}
	slog.Warn("upstream error body withheld", "request_id", rc.RequestID, "route", rc.EndpointType, "upstream_status", statusCode)
	return true
}

// withheldProviderError is the error a handler writes for err, an error from
// a provider that reports an upstream error status as an error whose message
// is the upstream's text rather than handing the body to the handler: the
// Anthropic and Gemini providers when a stream does not open, and the OpenAI
// provider on every Assistants and Vector Stores call. statusCode is the
// upstream status the provider returned with err, and 0 when err is not the
// provider's; below 400 there is no upstream error to withhold.
//
// It is err itself unless err is a *models.APIError whose message quotes a
// credential (see withholdUpstreamError). Then it is a copy of that error with
// upstreamErrorWithheld as its message: the caller gets the status, type and
// code it would get without withholding, written by the same writer.
func withheldProviderError(rc *models.RequestContext, statusCode int, err error) error {
	var apiErr *models.APIError
	if statusCode < http.StatusBadRequest || !errors.As(err, &apiErr) ||
		!withholdUpstreamError(rc, statusCode, []byte(apiErr.Message)) {
		return err
	}
	withheld := *apiErr
	withheld.Message = upstreamErrorWithheld
	return &withheld
}
