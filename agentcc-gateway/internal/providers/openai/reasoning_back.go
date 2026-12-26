package openai

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// DeepSeek refuses a request with tools in which an earlier assistant turn comes
// without its reasoning_content, while it thinks, and it thinks unless a request says
// otherwise. A client whose API has no place for the reasoning of another vendor's
// model (Anthropic Messages, Gemini), and many a chat client, does not send it back,
// and the turn may be another model's.
//
// At DeepSeek's own address, and for an entry of the type deepseek, the field goes out
// at once. Behind any other address nobody knows what the server wants: another vendor
// can refuse a field that it does not know. The request goes out as it is, and only
// when the server says that the field is missing is it sent once more, with it. The
// refused request ran nothing. The model is remembered for as long as the provider
// lives; an entry can have models of other makers behind the same address.

// wantsReasoningBack reports whether requests for model go out with the field at once.
func (p *Provider) wantsReasoningBack(model string) bool {
	if p.baseURLHost == "api.deepseek.com" || strings.EqualFold(strings.TrimSpace(p.configType), "deepseek") {
		return true
	}
	_, asked := p.askedReasoningBack.Load(model)
	return asked
}

// withReasoningBack sends req with send, and once more with the field when the server
// says that it is missing.
func (p *Provider) withReasoningBack(ctx context.Context, req *models.ChatCompletionRequest, send func(ctx context.Context, filled bool) error) error {
	err := send(ctx, false)
	if !missesReasoning(err) || !lacksReasoning(req) {
		return err
	}
	if err = send(models.NextRequest(ctx), true); err == nil {
		p.askedReasoningBack.Store(resolveModelName(req.Model), true)
	}
	return err
}

// missesReasoning reports whether err is a server's refusal of a request without
// reasoning_content: "The `reasoning_content` in the thinking mode must be passed back
// to the API.", "Missing `reasoning_content` field in the assistant message".
func missesReasoning(err error) bool {
	var refusal *models.APIError
	if !errors.As(err, &refusal) || refusal.ProviderStatus != http.StatusBadRequest {
		return false
	}
	text := strings.ToLower(refusal.Message)
	return strings.Contains(text, "reasoning_content") && (strings.Contains(text, "passed back") || strings.Contains(text, "missing"))
}

// lacksReasoning reports whether fillReasoning has something to add to req.
func lacksReasoning(req *models.ChatCompletionRequest) bool {
	return slices.ContainsFunc(req.Messages, func(m models.Message) bool {
		return m.Role == "assistant" && !m.Prefix && m.ReasoningContent == ""
	})
}

// thinkingIsOff reports whether req asks DeepSeek not to think. A thinking object
// decides; without one an effort of none does.
func thinkingIsOff(req *models.ChatCompletionRequest) bool {
	var thinking *struct {
		Type string `json:"type"`
	}
	if json.Unmarshal(req.Extra["thinking"], &thinking) == nil && thinking != nil {
		return thinking.Type == "disabled"
	}
	return reasoningEffort(req) == effortNone
}

// missingReasoning stands where a turn's reasoning is not known. DeepSeek asks
// only that the field is there.
const missingReasoning = " "

// fillReasoning gives every assistant turn of a request with tools the fields
// DeepSeek requires of it. A turn with calls and no text gets a null content: the
// field may be null but not left out.
func fillReasoning(req *models.ChatCompletionRequest) {
	tools := len(req.Tools) > 0
	for i := range req.Messages {
		tools = tools || req.Messages[i].HasCalls()
	}
	if !tools {
		return
	}
	messages := slices.Clone(req.Messages) // the caller's list may be sent elsewhere too
	for i := range messages {
		m := &messages[i]
		if m.Role != "assistant" || m.Prefix {
			continue
		}
		if m.ReasoningContent == "" {
			m.ReasoningContent = missingReasoning
		}
		if len(m.Content) == 0 && m.HasCalls() {
			m.Content = json.RawMessage("null")
		}
	}
	req.Messages = messages
}
