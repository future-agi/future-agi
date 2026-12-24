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

// messagesRoutingChain reports whether native pass-through would skip a chain
// that chat runs. These requests use canonical attempts and Messages rendering;
// a single native call keeps its lossless pass-through (including beta fields).
// So does one that needs it (nativeOnly) when its only chain is the one of the
// model without its provider: that chain must not refuse a call which the
// provider answers.
func (h *Handlers) messagesRoutingChain(rc *models.RequestContext, orgCfg *tenant.OrgConfig, nativeOnly func() bool) bool {
	if rc.Metadata["auto_model"] != "" ||
		h.effectiveFailover(orgCfg).IsEnabled() ||
		(orgCfg != nil && orgCfg.Routing != nil && customerRoutingOn(orgCfg.Routing)) {
		return true
	}
	return len(h.effectiveFallbackPlan(rc, rc.FallbackRoute())) > 0 &&
		(!h.onlyPlainFallbackPlan(rc, rc.FallbackRoute()) || !nativeOnly())
}

// messagesNativeOnly reports whether a Messages request to a native provider
// holds something that only its pass-through keeps: what the canonical path
// would refuse. unreadable is why the body could not be read, "" when it was.
func messagesNativeOnly(rc *models.RequestContext, body []byte, headers map[string]string, unreadable string) bool {
	return unreadable != "" || rc.Routing.ComputerUse.Required || messagesNativeHeaders(headers) ||
		messagesToolResultTranslationError(body) != nil || messagesRoutedTranslationError(body) != nil
}

// messagesNativeHeaders reports whether headers ask for a native version or beta
// feature, which the canonical adapters do not forward.
func messagesNativeHeaders(headers map[string]string) bool {
	version := headers["anthropic-version"]
	return headers["anthropic-beta"] != "" || (version != "" && version != "2023-06-01")
}

func messagesRoutingTranslationUnsupported() *models.APIError {
	return models.ErrBadRequest("messages_routing_translation_unsupported",
		"This Messages request contains native-only fields that cannot be preserved by the configured routing chain. Use a canonical-compatible Messages request or a route without automatic routing, retries or fallbacks.")
}

// messagesToolResultTranslationError applies the translator's text-only nested
// tool-result boundary to ALL canonical routes, not only native providers with
// routing enabled. Keep this separate from the native-field allowlist below:
// canonical routes also support gateway metadata such as session_id.
// It also refuses what the translator would otherwise lose without a word: an
// output cap that is not positive, and documents it has no form for. Native
// pass-through does not come here; Anthropic validates its own requests.
func messagesToolResultTranslationError(body []byte) *models.APIError {
	var req anthropictrans.MessagesRequest
	if json.Unmarshal(body, &req) != nil {
		return models.ErrBadRequest("invalid_request", "Invalid Messages request")
	}
	if req.MaxTokens <= 0 {
		return models.ErrBadRequest("invalid_max_tokens", "max_tokens must be 1 or more")
	}
	for _, turn := range req.Messages {
		if messagesString(turn.Content) {
			continue
		}
		if err := messagesDocumentTranslationError(turn.Content); err != nil {
			return err
		}
		var blocks []anthropictrans.ContentBlock
		if json.Unmarshal(turn.Content, &blocks) != nil {
			return models.ErrBadRequest("invalid_request", "Invalid Messages content")
		}
		for _, block := range blocks {
			if block.Type == "tool_result" && block.Content != nil && !messagesRoutableContent(block.Content, true) {
				if messagesToolResultHasMedia(block.Content) {
					return models.ErrBadRequest(anthropicfmt.CodeToolResultMediaUnsupported,
						"Images or other media inside tool_result blocks can't be sent to this model's provider through /v1/messages in this release. Use an Anthropic model with native pass-through (without automatic routing, retries or fallbacks), or put the image in a user content block outside tool_result.")
				}
				return messagesRoutingTranslationUnsupported()
			}
		}
	}
	return nil
}

// messagesDocumentTranslationError refuses the document blocks the translator
// cannot carry, so that no billed answer is given without the document. It reads
// only type and source: a search_result's source is a string, which ContentBlock
// does not decode.
func messagesDocumentTranslationError(content json.RawMessage) *models.APIError {
	var blocks []struct {
		Type   string          `json:"type"`
		Source json.RawMessage `json:"source"`
	}
	if json.Unmarshal(content, &blocks) != nil {
		return nil // Malformed content keeps the caller's own refusal.
	}
	for _, block := range blocks {
		switch block.Type {
		case "search_result":
			return models.ErrBadRequest("messages_document_unsupported",
				"search_result blocks can't be sent to this model's provider through /v1/messages. Put the text of the result in a text block, or use an Anthropic model with native pass-through (without automatic routing, retries or fallbacks).")
		case "document":
			var source struct {
				Type string `json:"type"`
				Data string `json:"data"`
			}
			_ = json.Unmarshal(block.Source, &source)
			if source.Type != "base64" && source.Type != "text" {
				return models.ErrBadRequest("messages_document_unsupported",
					"This document can't be sent to this model's provider through /v1/messages: its source must be base64 or text. Send the document's content as text, or as base64 if the model reads files, or use an Anthropic model with native pass-through (without automatic routing, retries or fallbacks).")
			}
			if source.Type == "text" && source.Data == "" {
				return models.ErrBadRequest("messages_document_unsupported",
					"This document has no text. Put its text in source.data.")
			}
		}
	}
	return nil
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
		case "image", "document", "audio", "video":
			return true
		}
	}
	return false
}

// messagesRoutedTranslationError refuses native-only semantics before sending
// a native request through the cross-provider routing chain. The canonical
// translator intentionally supports a subset of Messages; it cannot preserve
// thinking signatures, server tools, beta fields or every content-block type.
// Without a chain those bytes still take the native pass-through. Do not turn
// a configured chain off to accommodate them, or silently discard them.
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

// toolResult restricts nested blocks to the text that toolResultContent in
// the canonical translator preserves. Top-level images remain routable.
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
