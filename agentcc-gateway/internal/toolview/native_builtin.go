package toolview

import (
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// nativeBuiltinIdentity describes only known native declaration envelopes.
// The policy identity is the exact wire type, including its version (as with
// models.Tool.Capability), never the Messages invocation name. New versions,
// foreign-protocol types and computer-use declarations require their own schema;
// a generic capability alias or a type prefix cannot admit them here.
//
// Provider options do not change this identity. Leave their validation to the
// provider and retain their original spans, rather than decoding/re-encoding
// payloads or treating option strings as function/capability names.
func nativeBuiltinIdentity(protocol models.NativeProtocol, tool *nativeNode) (string, bool) {
	if tool == nil || tool.kind != '{' {
		return "", false
	}
	// A built-in must not also declare a custom function identity/schema.
	for _, key := range []string{"function", "input_schema", "parameters"} {
		if tool.field(key) != nil {
			return "", false
		}
	}
	typ := tool.field("type").str()
	switch protocol {
	case models.NativeResponses:
		if tool.field("name") != nil {
			return "", false
		}
		switch typ {
		case "web_search", "web_search_2025_08_26",
			"web_search_preview", "web_search_preview_2025_03_11",
			"file_search", "code_interpreter", "image_generation":
			return typ, true
		}
	case models.NativeMessages:
		var name string
		switch typ {
		case "web_search_20250305":
			name = "web_search"
		case "web_fetch_20250910":
			name = "web_fetch"
		case "code_execution_20250522", "code_execution_20250825":
			name = "code_execution"
		default:
			return "", false
		}
		// These versioned schemas prescribe a fixed invocation name, not an
		// application-defined function name that may override the wire type.
		return typ, tool.field("name").str() == name
	}
	return "", false
}

// retained holds the tools that a policy leaves in a request, and the names of those
// that it takes out.
type retained struct {
	functions map[string]bool // by name
	builtins  map[string]bool // the provider's own tools and MCP servers, by policy name
	removed   map[string]bool // both, by policy name
}

// namesRemoved reports whether a result says that it comes from a tool that goes.
// Any other field of it, documented or not, is no reason to refuse the request: it
// declares no tool, and the provider reads it or refuses it.
func (r retained) namesRemoved(result *nativeNode) bool {
	return slices.ContainsFunc([]string{"name", "namespace", "tool_name", "toolset_name"}, func(field string) bool {
		return r.removed[result.field(field).str()]
	})
}

// messagesProviderCalls gives, for each tool that Anthropic runs, the names of the
// calls it makes. A result has the type <name>_tool_result.
var messagesProviderCalls = map[string][]string{
	"web_search_20250305":     {"web_search"},
	"web_fetch_20250910":      {"web_fetch"},
	"code_execution_20250522": {"code_execution"},
	"code_execution_20250825": {"code_execution", "bash_code_execution", "text_editor_code_execution"},
}

// responsesProviderItems gives, for each item that is a call of a tool that OpenAI
// runs, with its result, the tools that make it.
var responsesProviderItems = map[string][]string{
	"web_search_call":       {"web_search", "web_search_2025_08_26", "web_search_preview", "web_search_preview_2025_03_11"},
	"file_search_call":      {"file_search"},
	"code_interpreter_call": {"code_interpreter"},
	"image_generation_call": {"image_generation"},
}

// makesItem reports whether a tool of OpenAI's own that goes makes the item typ, and
// none that stays does.
func (r retained) makesItem(typ string) bool {
	makers := responsesProviderItems[typ]
	return slices.ContainsFunc(makers, func(tool string) bool { return r.removed[tool] }) &&
		!slices.ContainsFunc(makers, func(tool string) bool { return r.builtins[tool] })
}

// makesCall is makesItem for a call named name of a tool of Anthropic's own.
func (r retained) makesCall(name string) bool {
	goes, stays := false, false
	for tool, calls := range messagesProviderCalls {
		if slices.Contains(calls, name) {
			goes, stays = goes || r.removed[tool], stays || r.builtins[tool]
		}
	}
	return goes && !stays
}

// providerItem says of an item of the Responses API whether it is one of a tool that
// the provider runs, or of the provider's own (known), and whether it can stay (ok). It
// can unless its tool, or its MCP server, goes: one that the request does not offer any
// more is no reason to refuse. An answer to a question whether a server may be called
// needs the question.
func (r retained) providerItem(item *nativeNode, calls map[string]bool) (known, ok bool) {
	server := item.field("server_label").str()
	switch typ := item.field("type").str(); typ {
	case "mcp_list_tools", "mcp_call":
		return server != "", !r.removed["mcp:"+server]
	case "mcp_approval_request":
		rememberNativeQuestion(calls, item.field("id"))
		return server != "", !r.removed["mcp:"+server]
	case "mcp_approval_response":
		id := item.field("approval_request_id")
		return true, nativeCallID(id) && calls[nativeQuestion+id.text]
	case "compaction", "compaction_trigger": // what was said before, sealed by the provider
		return true, true
	default:
		return responsesProviderItems[typ] != nil, !r.makesItem(typ)
	}
}

// providerBlock is providerItem for a block of a message. A result comes after its call.
func (r retained) providerBlock(part *nativeNode, calls map[string]bool) (known, ok bool) {
	typ, id := part.field("type").str(), part.field("tool_use_id")
	switch typ {
	case "server_tool_use":
		rememberNativeCall(calls, part.field("id"))
		return true, !r.makesCall(part.field("name").str()) && !nativeReferenceFields(part)
	case "mcp_tool_use":
		rememberNativeCall(calls, part.field("id"))
		return true, !r.removed["mcp:"+part.field("server_name").str()] && !nativeReferenceFields(part)
	case "mcp_tool_result":
		return true, !nativeOtherReferenceFields(part) && !r.namesRemoved(part) &&
			nativeResultOf(id, part.field("content"), models.NativeMessages, r, calls)
	}
	name, result := strings.CutSuffix(typ, "_tool_result")
	if !result {
		return false, false
	}
	return true, !r.makesCall(name) && !nativeOtherReferenceFields(part) && !r.namesRemoved(part) &&
		nativeCallID(id) && calls[id.text] && !nativeSequence(part.field("content"), true, func(found *nativeNode) bool {
		// What the tool found, or the error: web_search_result, web_search_tool_result_error.
		// A search for tools names them.
		return nativeReferenceFields(found) || !strings.HasPrefix(found.field("type").str(), name+"_") ||
			nativeSequence(found.field("tool_references"), false, r.namesRemoved)
	})
}
