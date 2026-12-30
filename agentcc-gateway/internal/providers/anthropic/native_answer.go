package anthropic

import (
	"encoding/json"
	"fmt"
	"net/http"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/anthropicfmt"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

// AnswerFromNative reads a Messages API response body, which /v1/messages
// relays as the provider sent it, into the canonical response the output
// checks read: its text, tool calls and stop reason, translated as a chat
// request's answer is. The relayed body itself is not changed.
func AnswerFromNative(body []byte) (*models.ChatCompletionResponse, error) {
	var resp anthropicResponse
	if err := json.Unmarshal(body, &resp); err != nil {
		return nil, err
	}
	return translateResponse(&resp), nil
}

// FinishReason is a Messages API stop_reason as the canonical finish reason.
func FinishReason(stopReason string) string {
	return mapStopReason(stopReason)
}

// NativeError is the provider's refusal of a native call, streamed or not: an answer
// with status, headers and body. Retries, failover and the caller all read this one
// form, so both kinds of call are judged by the provider's own status, wait as long as
// it asks and carry the code made from that status, with a code of the provider's own
// before it. secrets are removed from its text.
func NativeError(status int, headers http.Header, body []byte, secrets ...string) *models.APIError {
	e := common.NativeHTTPError(status, body, secrets...)
	if e.Code == "" {
		e.Code, e.SynthesizedCode = fmt.Sprintf("provider_%d", status), true
	}
	if status < http.StatusBadRequest {
		e.Status = http.StatusBadGateway // a redirect, say: a host that does not serve the call
	}
	e.DetailCode = anthropicfmt.DetailCode(body)
	if status == http.StatusBadRequest && strings.Contains(strings.ToLower(string(body)), "extra usage") {
		e.Code = "anthropic_oauth_extra_usage_required"
		e.DetailCode = e.Code
	}
	e.RetryAfter = headers.Get("Retry-After")
	return e
}

// NativeStreamError is NativeError for an error event of a native stream.
func NativeStreamError(data []byte, secrets ...string) *models.APIError {
	return parseStreamError(data, secrets...)
}
