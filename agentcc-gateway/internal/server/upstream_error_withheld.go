package server

import (
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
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

// readBoundedErrorBody reads up to limit+1 bytes from r and reports whether
// the body exceeded limit (was cut at the read cap). A body cut at the cap
// cannot be checked whole and is withheld in favor of upstreamErrorWithheld.
func readBoundedErrorBody(r io.Reader, limit int64) ([]byte, bool) {
	body, _ := io.ReadAll(io.LimitReader(r, limit+1))
	if int64(len(body)) > limit {
		return body[:limit], true
	}
	return body, false
}

// logUpstreamErrorWithheld records a withheld upstream error body without
// logging any of the body bytes.
func logUpstreamErrorWithheld(rc *models.RequestContext, statusCode int) {
	slog.Warn("upstream error body withheld", "request_id", rc.RequestID, "route", rc.EndpointType, "upstream_status", statusCode)
}

func withholdUpstreamError(rc *models.RequestContext, statusCode int, body []byte) bool {
	if !rc.ContainsSecret(body) {
		return false
	}
	logUpstreamErrorWithheld(rc, statusCode)
	return true
}

func withholdRemovedProviderSecrets(rc *models.RequestContext, statusCode int, apiErr *models.APIError) bool {
	if !rc.MatchesRemovedSecrets(apiErr) {
		return false
	}
	logUpstreamErrorWithheld(rc, statusCode)
	return true
}

func withholdRemovedRequestSecrets(rc *models.RequestContext, statusCode int) bool {
	if !rc.MatchesRemovedErrorSecrets() {
		return false
	}
	logUpstreamErrorWithheld(rc, statusCode)
	return true
}

// withheldProviderError is the error a handler writes for err, an error a
// provider returned in place of an answer, whose message can carry text the
// handler never sees otherwise. Two kinds of caller pass it one:
//   - the Assistants and Vector Stores handlers, for the OpenAI provider, which
//     reports an upstream status outside 2xx as an error whose message is the
//     upstream's text rather than handing the body to the handler;
//   - the native Anthropic routes (messages, with and without a stream, and
//     count_tokens) and the native GenAI routes (generateContent,
//     streamGenerateContent, countTokens and embedContent), for every error
//     their providers return, such as the one for a call that got no
//     response, a refused connection or a failed DNS lookup. That error names
//     the kind of failure only, not the URL called (see
//     common.NativeRelayFailure).
//
// statusCode is the upstream status the provider returned with err, for the
// operator log only, and 0 when there is none, such as for a call that
// reached no upstream or an error that is not the provider's. The native
// routes pass 0 for every error: beside a call that reached no upstream their
// providers return the gateway's own 502, not an upstream's status.
//
// It is err itself unless err is a *models.APIError whose message quotes a
// credential (see withholdUpstreamError), whatever statusCode is: 0, a
// redirect the provider did not follow, or an error status. Then it is a copy
// of that error with upstreamErrorWithheld as its message: the caller gets the
// status, type and code it would get without withholding, written by the same
// writer, in the route's own error format.
func withheldProviderError(rc *models.RequestContext, statusCode int, err error) error {
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) {
		return err
	}
	if apiErr.Message == upstreamErrorWithheld {
		logUpstreamErrorWithheld(rc, statusCode)
	} else if !withholdUpstreamError(rc, statusCode, []byte(apiErr.Message)) &&
		!withholdUpstreamError(rc, statusCode, []byte(apiErr.Type)) &&
		!withholdUpstreamError(rc, statusCode, []byte(apiErr.Code)) &&
		!withholdRemovedProviderSecrets(rc, statusCode, apiErr) {
		return err
	}
	mappedStatus := statusCode
	if mappedStatus == 0 {
		mappedStatus = apiErr.ProviderStatus
	}
	if mappedStatus == 0 {
		mappedStatus = apiErr.UpstreamStatus
	}
	withheld := *apiErr
	withheld.Message = upstreamErrorWithheld
	withheld.Type = models.ErrTypeUpstream
	withheld.Code = fmt.Sprintf("provider_%d", mappedStatus)
	withheld.SynthesizedType = true
	withheld.SynthesizedCode = true
	withheld.Param = nil
	if meta := copyErrorMetadata(apiErr.Metadata); len(meta) > 0 {
		delete(meta, "provider_type")
		delete(meta, "provider_code")
		if len(meta) > 0 {
			withheld.Metadata = meta
		} else {
			withheld.Metadata = nil
		}
	}
	return &withheld
}

// relayStreamReadFailure is the text a stream relay reports for err, a
// failure to read the next event of a relayed stream: for an event over
// streaming.MaxEventBytes, the text of streaming.ErrEventTooLarge, a fixed
// one; for any other failure, what common.RelayReadFailure gives it. Neither
// holds any of a read error's own text, such as the connection's addresses.
func relayStreamReadFailure(err error) string {
	if errors.Is(err, streaming.ErrEventTooLarge) {
		return streaming.ErrEventTooLarge.Error()
	}
	return common.RelayReadFailure(err)
}

// operatorReadError is the stream read error an operator log records: the
// error's own text, except that a connection error's local and remote
// addresses are left out. A base URL whose user information was read as a
// host and port puts that text into the remote address. The operation, the
// network and the cause stay, so the log keeps its diagnosis.
func operatorReadError(err error) error {
	var opErr *net.OpError
	if !errors.As(err, &opErr) || opErr.Err == nil || (opErr.Source == nil && opErr.Addr == nil) {
		return err
	}
	withoutAddrs := opErr.Op + " " + opErr.Net + ": " + opErr.Err.Error()
	return errors.New(strings.Replace(err.Error(), opErr.Error(), withoutAddrs, 1))
}

// relayStreamReadError is the error for err, a failure to read the next
// event of a relayed stream; what names the stream, such as "anthropic
// stream". A *models.APIError in err, such as the gateway's own 503 the
// computer-use gate ends a stream with, is returned as it is, with its status
// and code. Otherwise it is common.RelayReadError's error for err, and for an
// event over streaming.MaxEventBytes the same 502 naming that failure
// (relayStreamReadFailure).
func relayStreamReadError(err error, what string) *models.APIError {
	var apiErr *models.APIError
	if errors.As(err, &apiErr) {
		return apiErr
	}
	if errors.Is(err, streaming.ErrEventTooLarge) {
		return models.ErrUpstreamProvider(0, what+" could not be read: "+relayStreamReadFailure(err))
	}
	return common.RelayReadError(err, 0, what)
}
