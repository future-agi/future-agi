package server

import (
	"encoding/json"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/anthropicfmt"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	anthropictrans "github.com/futureagi/agentcc-gateway/internal/translation/anthropic"
)

// messagesRoutingChain reports whether a single pass-through call would skip a
// chain that chat runs. Such a request uses canonical attempts and Messages
// rendering, or messagesChain where the translation would lose a part of it; a
// single native call keeps its lossless pass-through (including beta fields).
// So does one whose only chain is that of the model without its provider, or with
// it in another letter case (onlyPlainFallbackPlan): the canonical path changes
// what the provider and the caller get, and a chain saved under another name is no
// reason to do that to a call the provider answers. Its chain runs around the
// pass-through (messagesChain).
func (h *Handlers) messagesRoutingChain(rc *models.RequestContext, orgCfg *tenant.OrgConfig) bool {
	if rc.Metadata["auto_model"] != "" ||
		h.effectiveFailover(orgCfg).IsEnabled() ||
		(orgCfg != nil && orgCfg.Routing != nil && customerRoutingOn(orgCfg.Routing)) {
		return true
	}
	return len(h.effectiveFallbackPlan(rc, rc.FallbackRoute())) > 0 &&
		!h.onlyPlainFallbackPlan(rc, rc.FallbackRoute())
}

func messagesRoutingTranslationUnsupported() *models.APIError {
	return models.ErrBadRequest("messages_routing_translation_unsupported",
		"This Messages request contains native-only fields that cannot be sent to the provider of this model. Use a canonical-compatible Messages request, or a model of a provider that speaks the Messages API.")
}

func messagesContainerUploadUnsupported() *models.APIError {
	return models.ErrBadRequest("unsupported_content",
		"This /v1/messages route translates requests and cannot forward container_upload file references. Send the file as an inline document in a user message outside tool_result, or use native Anthropic passthrough with a key that can access the file.")
}

// messagesToolResultTranslationError applies the translator's nested tool-result
// boundary (text and pictures) to ALL canonical routes, not only native providers with
// routing enabled. Keep this separate from the native-field allowlist below:
// canonical routes also support gateway metadata such as session_id.
// A container_upload block is refused too, in any turn and in a tool result: it names a
// file in an Anthropic account, and the translation has no form for it. Other
// content that is refused here keeps its code, also beside such a block: a document, audio
// or video in the same tool result, for one. Only the general code of a tool result gives
// way to this one.
// What the translator leaves out of a message besides is named in a header and refused
// by nobody (messagesLeftOut). Native pass-through does not come here; Anthropic
// validates its own requests.
func messagesToolResultTranslationError(body []byte) *models.APIError {
	var req anthropictrans.MessagesRequest
	if json.Unmarshal(body, &req) != nil {
		return models.ErrBadRequest("invalid_request", "Invalid Messages request")
	}
	upload := false // a container_upload block outside a tool result
	for _, turn := range req.Messages {
		if messagesString(turn.Content) {
			continue
		}
		// The source of a search_result is a string, which ContentBlock does not decode, so
		// such a request has never been translated.
		if messagesHasBlock(turn.Content, "search_result") {
			return models.ErrBadRequest("messages_document_unsupported",
				"search_result blocks can't be sent to this model's provider through /v1/messages. Put the text of the result in a text block, or use an Anthropic model.")
		}
		var blocks []anthropictrans.ContentBlock
		if json.Unmarshal(turn.Content, &blocks) != nil {
			return models.ErrBadRequest("invalid_request", "Invalid Messages content")
		}
		for _, block := range blocks {
			upload = upload || block.Type == "container_upload"
			if block.Type == "tool_result" && block.Content != nil && !messagesResultTranslates(block.Content) {
				if messagesToolResultHasMedia(block.Content) {
					return models.ErrBadRequest(anthropicfmt.CodeToolResultMediaUnsupported,
						"Documents, audio or video inside tool_result blocks can't be sent to this model's provider through /v1/messages in this release. Use an Anthropic model, or put the document in a user content block outside tool_result.")
				}
				if messagesHasBlock(block.Content, "container_upload") {
					return messagesContainerUploadUnsupported()
				}
				return messagesRoutingTranslationUnsupported()
			}
		}
	}
	if upload {
		return messagesContainerUploadUnsupported()
	}
	return nil
}

// messagesHasBlock reports a block of that kind in a list of content blocks.
func messagesHasBlock(content json.RawMessage, kind string) bool {
	var blocks []struct {
		Type string `json:"type"`
	}
	_ = json.Unmarshal(content, &blocks) // malformed content has a refusal of its own
	for _, block := range blocks {
		if block.Type == kind {
			return true
		}
	}
	return false
}

// maxTokensUnsupported is messagesLeftOut's word for a max_tokens below 1.
const maxTokensUnsupported = "max_tokens_unsupported"

// messagesLeftOut names what the translation of body leaves out and nobody else names: a
// document that is only named, by an address or the id of a file, or has blocks of its
// own, each document in a turn of the assistant, and a max_tokens below 1. The request is
// answered without it, and x-agentcc-translation-drops says so.
func messagesLeftOut(body []byte) []string {
	var req struct {
		MaxTokens *float64 `json:"max_tokens"`
		Messages  []struct {
			Role    string          `json:"role"`
			Content json.RawMessage `json:"content"`
		} `json:"messages"`
	}
	if json.Unmarshal(body, &req) != nil {
		return nil
	}
	var left []string
	for _, turn := range req.Messages {
		var blocks []struct {
			Type   string          `json:"type"`
			Source json.RawMessage `json:"source"`
		}
		if messagesString(turn.Content) || json.Unmarshal(turn.Content, &blocks) != nil {
			continue
		}
		for _, block := range blocks {
			var source struct {
				Type string `json:"type"`
				Data string `json:"data"`
			}
			if block.Type != "document" || turn.Role != "assistant" && json.Unmarshal(block.Source, &source) == nil &&
				(source.Type == "base64" || source.Type == "text" && source.Data != "") {
				continue
			}
			left = []string{"document_unsupported"}
		}
	}
	if req.MaxTokens != nil && *req.MaxTokens < 1 {
		left = append(left, maxTokensUnsupported)
	}
	return left
}

// messagesToolResultHasMedia distinguishes media from other incompatible nested
// content. Annotations, tool blocks and malformed content keep the generic error.
func messagesToolResultHasMedia(raw json.RawMessage) bool {
	var blocks []map[string]json.RawMessage
	if json.Unmarshal(raw, &blocks) != nil {
		return false
	}
	for _, block := range blocks {
		var kind string
		if json.Unmarshal(block["type"], &kind) != nil {
			continue
		}
		switch kind {
		case "document", "audio", "video":
			return true
		}
	}
	return false
}

// messagesRoutedTranslationError names what the canonical translator cannot carry
// of a request to a provider that speaks the Messages API: thinking signatures,
// server tools, beta fields, cache marks, many a content block. The translator
// supports a subset of Messages on purpose. Such a request is not translated, with
// or without a routing chain (messagesNeedsPassThrough, messagesChain): neither the
// chain nor any of these may be dropped silently.
func messagesRoutedTranslationError(body []byte) *models.APIError {
	var top map[string]json.RawMessage
	if json.Unmarshal(body, &top) != nil {
		return models.ErrBadRequest("invalid_request", "Invalid Messages request")
	}
	refuse := messagesRoutingTranslationUnsupported
	if !messagesOnlyFields(top, "model messages max_tokens stream system temperature top_p stop_sequences tools tool_choice") {
		return refuse()
	}
	// System arrays carry cache-control or other native annotations which the
	// outbound adapters cannot all preserve. Plain strings are lossless.
	if raw := top["system"]; raw != nil && !messagesString(raw) {
		return refuse()
	}
	var turns []map[string]json.RawMessage
	if json.Unmarshal(top["messages"], &turns) != nil {
		return refuse()
	}
	for _, turn := range turns {
		if !messagesOnlyFields(turn, "role content") || !messagesRoutableContent(turn["content"], false) {
			return refuse()
		}
	}
	if raw := top["tools"]; raw != nil {
		var tools []map[string]json.RawMessage
		if json.Unmarshal(raw, &tools) != nil {
			return refuse()
		}
		for _, tool := range tools {
			if !messagesOnlyFields(tool, "name description input_schema") {
				return refuse()
			}
		}
	}
	if raw := top["tool_choice"]; raw != nil {
		var choice map[string]json.RawMessage
		if json.Unmarshal(raw, &choice) != nil || !messagesOnlyFields(choice, "type name") {
			return refuse()
		}
		var kind string
		_ = json.Unmarshal(choice["type"], &kind)
		if kind != "auto" && kind != "any" && kind != "none" && kind != "tool" {
			return refuse()
		}
	}
	return nil
}

func messagesOnlyFields(object map[string]json.RawMessage, allowed string) bool {
	fields := strings.Fields(allowed)
	for key := range object {
		if !slices.Contains(fields, key) {
			return false
		}
	}
	return true
}

func messagesString(raw json.RawMessage) bool {
	var text string
	return len(raw) > 0 && raw[0] == '"' && json.Unmarshal(raw, &text) == nil
}

// toolResult restricts nested blocks to text: a provider that speaks the Messages API
// is sent anything else in them as the caller wrote it. Top-level images remain
// routable.
func messagesRoutableContent(raw json.RawMessage, toolResult bool) bool {
	if messagesString(raw) {
		return true
	}
	var blocks []map[string]json.RawMessage
	if json.Unmarshal(raw, &blocks) != nil {
		return false
	}
	for _, block := range blocks {
		var kind string
		_ = json.Unmarshal(block["type"], &kind)
		if toolResult && kind != "text" {
			return false
		}
		switch kind {
		case "text":
			if !messagesOnlyFields(block, "type text") {
				return false
			}
		case "image":
			var source map[string]json.RawMessage
			if !messagesOnlyFields(block, "type source") || json.Unmarshal(block["source"], &source) != nil ||
				!messagesOnlyFields(source, "type media_type data url") {
				return false
			}
		case "tool_use":
			if !messagesOnlyFields(block, "type id name input") {
				return false
			}
		case "tool_result":
			if !messagesOnlyFields(block, "type tool_use_id content") || !messagesRoutableContent(block["content"], true) {
				return false
			}
		default:
			return false
		}
	}
	return true
}

// messagesResultTranslates reports whether the canonical translator preserves the
// content of a tool result (toolResultBlocks): text and pictures.
func messagesResultTranslates(raw json.RawMessage) bool {
	var blocks []struct {
		Type string `json:"type"`
	}
	if !messagesString(raw) && json.Unmarshal(raw, &blocks) != nil {
		return false
	}
	for _, block := range blocks {
		if block.Type != "text" && block.Type != "image" {
			return false
		}
	}
	return messagesRoutableContent(raw, false)
}

// messagesNativeHeaders reports whether a Messages request has version or beta
// headers that only Anthropic's own API reads.
func messagesNativeHeaders(headers map[string]string) bool {
	version := headers["anthropic-version"]
	return headers["anthropic-beta"] != "" || version != "" && version != "2023-06-01"
}

// messagesNeedsPassThrough reports whether the translation would lose something of
// a Messages request to a provider that speaks this API: it refuses such a request
// (messagesRoutedTranslationError, messagesToolResultTranslationError) or leaves a
// document out (messagesLeftOut). A max_tokens below 1 is no loss: the model gets the
// adapter's own limit, where Anthropic would refuse the number.
func messagesNeedsPassThrough(body []byte, headers map[string]string) bool {
	return messagesNativeHeaders(headers) || messagesRoutedTranslationError(body) != nil || messagesToolResultTranslationError(body) != nil ||
		slices.ContainsFunc(messagesLeftOut(body), func(what string) bool { return what != maxTokensUnsupported })
}
