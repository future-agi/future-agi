package anthropic

import (
	"encoding/json"

	"github.com/futureagi/agentcc-gateway/internal/models"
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

// NativeError is the provider's refusal of a native call, an answer with status and
// body, as a chat call of this adapter reports it: with the status and the code by
// which retries and failover judge it. secrets are removed from its text.
func NativeError(status int, body []byte, secrets ...string) *models.APIError {
	return parseAnthropicError(status, body, secrets...)
}

// NativeStreamError is NativeError for an error event of a native stream.
func NativeStreamError(data []byte, secrets ...string) *models.APIError {
	return parseStreamError(data, secrets...)
}
