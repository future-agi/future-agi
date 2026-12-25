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
	builtins  map[string]bool // the provider's own tools, by policy name
	removed   map[string]bool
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

// providerItem reports whether typ is the item of a tool of OpenAI's own that stays.
func (r retained) providerItem(typ string) bool {
	return slices.ContainsFunc(responsesProviderItems[typ], func(tool string) bool { return r.builtins[tool] })
}

// providerBlock says of a block of a message whether it is a call of a tool that
// Anthropic runs, or its result (known), and whether it can stay (ok): the tool, or
// the MCP server, stays, and a result comes after its call.
func (r retained) providerBlock(part *nativeNode, calls map[string]bool) (known, ok bool) {
	typ, id := part.field("type").str(), part.field("tool_use_id")
	switch typ {
	case "server_tool_use":
		rememberNativeCall(calls, part.field("id"))
		return true, r.makesCall(part.field("name").str()) && !nativeReferenceFields(part)
	case "mcp_tool_use":
		rememberNativeCall(calls, part.field("id"))
		return true, r.builtins["mcp:"+part.field("server_name").str()] && !nativeReferenceFields(part)
	case "mcp_tool_result":
		return true, !nativeOtherReferenceFields(part) && !r.namesRemoved(part) &&
			nativeResultOf(id, part.field("content"), models.NativeMessages, r, calls)
	}
	name, result := strings.CutSuffix(typ, "_tool_result")
	if !result {
		return false, false
	}
	return true, r.makesCall(name) && !nativeOtherReferenceFields(part) && !r.namesRemoved(part) &&
		nativeCallID(id) && calls[id.text] && !nativeSequence(part.field("content"), true, func(found *nativeNode) bool {
		// What the tool found, or the error: web_search_result, web_search_tool_result_error.
		return nativeReferenceFields(found) || !strings.HasPrefix(found.field("type").str(), name+"_")
	})
}

// makesCall reports whether a tool of Anthropic's own that stays makes calls named
// name.
func (r retained) makesCall(name string) bool {
	for tool, calls := range messagesProviderCalls {
		if r.builtins[tool] && slices.Contains(calls, name) {
			return true
		}
	}
	return false
}
