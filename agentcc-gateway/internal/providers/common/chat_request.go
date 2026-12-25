package common

import (
	"slices"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// ChatRequestForUpstream makes a per-dispatch copy of the request. The messages
// and tool calls are copied only when one of them changes. Otherwise the copy
// shares them with req while it is sent. Nobody writes into a list that is
// shared: a check that rewrites the request does so on a copy, and then gives
// the request that new list.
// OpenRouter continuation fields belong only to an OpenRouter-type instance,
// never to another upstream that happens to use the same wire format.
// Keep the canonical transcript intact for retries/fallbacks back to OpenRouter.
// Other nested payloads (including raw JSON bytes) remain read-only.
func ChatRequestForUpstream(req *models.ChatCompletionRequest, usesOpenRouter bool) models.ChatCompletionRequest {
	out := *req
	if !slices.ContainsFunc(req.Messages, func(m models.Message) bool { return changesForUpstream(m, usesOpenRouter) }) {
		return textToolResults(out)
	}
	out.Messages = slices.Clone(req.Messages)
	for i := range out.Messages {
		message := &out.Messages[i]
		message.ToolCalls = slices.Clone(message.ToolCalls)
		// Strict upstreams answer 400 to it; the OpenAI-compatible provider
		// puts it back for one that documents it.
		message.Prefix = false
		message.IsError = false
		if usesOpenRouter {
			continue
		}
		message.Reasoning = ""
		message.ReasoningDetails = nil
		for j := range message.ToolCalls {
			message.ToolCalls[j].ExtraContent = nil
		}
	}
	return textToolResults(out)
}

// textToolResults keeps a request translated from another dialect sendable: a
// chat completions tool message takes text only. A caller's own chat request
// goes on as it was sent.
func textToolResults(req models.ChatCompletionRequest) models.ChatCompletionRequest {
	if req.TranslatedFrom != "" {
		messages, _ := models.PicturesFor(models.RouteChat, &req)
		req.Messages = PicturesAfterToolResults(messages)
	}
	return req
}

// changesForUpstream says whether m keeps ChatRequestForUpstream from sharing
// the list: a field of it changes here, or it has images or audio, which a
// later attempt can clear in req while this one is still being sent.
func changesForUpstream(m models.Message, usesOpenRouter bool) bool {
	return m.Prefix || m.IsError || m.Images != nil || m.Audio != nil || !usesOpenRouter && (m.Reasoning != "" || m.ReasoningDetails != nil ||
		slices.ContainsFunc(m.ToolCalls, func(call models.ToolCall) bool { return call.ExtraContent != nil }))
}
