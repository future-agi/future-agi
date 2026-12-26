package toolview

import (
	"context"
	"strings"
	"unicode/utf8"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Reference checks follow protocol locations, never arbitrary strings or opaque
// extension objects. Unknown selectors/items and ID-only history stay closed:
// removing a declaration cannot silently invalidate an unresolvable reference.
// The result of a call that stands before it in the body, or in the stored response
// that the body continues, is no such reference: the call names its tool.
//
// stays holds the tools that are not removed. stored gives the body of a response
// that the gateway keeps for the caller, nil for one it does not have.
func nativeReferences(protocol models.NativeProtocol, root *nativeNode, stays retained, stored func(id string) []byte) bool {
	functions := stays.functions
	if nativeReferenceFields(root) {
		return true
	}
	switch protocol {
	case models.NativeMessages, models.NativeResponses:
		calls := map[string]bool{} // the ids of the calls and questions so far, each to a tool that stays
		if root.field("toolChoice") != nil || root.field("toolConfig") != nil || root.field("tool_config") != nil {
			return true
		}
		if choice := root.field("tool_choice"); choice != nil && nativeChoice(protocol, choice, stays) {
			return true
		}
		if protocol == models.NativeMessages {
			if nativeContent(root.field("system"), protocol, stays, calls) {
				return true
			}
			return nativeSequence(root.field("messages"), false, func(message *nativeNode) bool {
				return nativeReferenceFields(message) || nativeContent(message.field("content"), protocol, stays, calls)
			})
		}
		if nativeSet(root.field("conversation")) {
			return true // Its history is at the provider only.
		}
		if previous := root.field("previous_response_id"); nativeSet(previous) && !nativeStoredCalls(previous, stays, calls, stored) {
			return true
		}
		input := root.field("input")
		if input != nil && input.kind == '"' {
			return false
		}
		return nativeSequence(input, false, func(item *nativeNode) bool {
			if nativeReferenceFields(item) {
				return true
			}
			if typ := item.field("type"); typ != nil && typ.kind != '"' {
				return true
			}
			switch item.field("type").str() {
			case "", "message":
				if item.field("role").str() == "" {
					return true
				}
				return nativeContent(item.field("content"), protocol, stays, calls)
			case "function_call", "custom_tool_call":
				rememberNativeCall(calls, item.field("call_id"))
				return nativeUnresolvedFunction(item.field("name"), functions)
			case "function_call_output", "custom_tool_call_output":
				return stays.namesRemoved(item) || !nativeResultOf(item.field("call_id"), item.field("output"), protocol, stays, calls)
			case "reasoning":
				return !nativeReasoningItem(item)
			default:
				known, ok := stays.providerItem(item, calls)
				return !known || !ok
			}
		})
	case models.NativeGenAI:
		if root.field("tool_choice") != nil || root.field("toolChoice") != nil {
			return true
		}
		cfg, ambiguous := nativeAlias(root, "toolConfig", "tool_config")
		if ambiguous || (cfg != nil && nativeGeminiChoice(cfg, functions)) {
			return true
		}
		checkContent := func(content *nativeNode) bool {
			if nativeReferenceFields(content) || content.field("type") != nil {
				return true
			}
			return nativeSequence(content.field("parts"), true, func(part *nativeNode) bool {
				if part.field("type") != nil {
					return true // A foreign/unknown item envelope is not a Gemini part.
				}
				// A part may carry text, data and opaque payloads. Only the two
				// function reference fields have name semantics here.
				for _, key := range []string{"tool_calls", "tool_call_id", "tool_use_id", "tool_choice", "toolChoice", "toolConfig", "tool_config"} {
					if part.field(key) != nil {
						return true
					}
				}
				for _, pair := range [][2]string{{"functionCall", "function_call"}, {"functionResponse", "function_response"}} {
					reference, ambiguous := nativeAlias(part, pair[0], pair[1])
					if ambiguous || (reference != nil && (reference.kind != '{' || nativeUnresolvedFunction(reference.field("name"), functions))) {
						return true
					}
				}
				return false
			})
		}
		system, ambiguous := nativeAlias(root, "systemInstruction", "system_instruction")
		if ambiguous || (system != nil && system.kind != '"' && (system.kind != '{' || checkContent(system))) {
			return true
		}
		return nativeSequence(root.field("contents"), true, checkContent)
	default:
		return true
	}
}

// Only retained Function declarations resolve a named function reference.
// Nonempty undeclared names and builtin spellings without a Function stay closed.
func nativeUnresolvedFunction(n *nativeNode, functions map[string]bool) bool {
	return n == nil || n.kind != '"' || n.text == "" || !functions[n.text]
}

func nativeAlias(n *nativeNode, camel, snake string) (*nativeNode, bool) {
	a, b := n.field(camel), n.field(snake)
	if a != nil {
		return a, b != nil
	}
	return b, false
}

// nativeSequence accepts only the container forms supported at this location.
func nativeSequence(n *nativeNode, singleton bool, check func(*nativeNode) bool) bool {
	if n == nil || n.kind == 'n' {
		return false
	}
	items, ok := nativeList(n, singleton)
	if !ok {
		return true
	}
	for _, item := range items {
		if item.kind != '{' || check(item) {
			return true
		}
	}
	return false
}

// References in these fields are not native declarations or free-form text.
// Call this only on protocol containers, never on extension/payload objects.
func nativeReferenceFields(n *nativeNode) bool {
	return nativeOtherReferenceFields(n) || n.field("tool_use_id") != nil
}

// nativeOtherReferenceFields is nativeReferenceFields for the result of a call in a
// message, whose own reference is tool_use_id.
func nativeOtherReferenceFields(n *nativeNode) bool {
	for _, key := range []string{"functionCall", "function_call", "functionResponse", "function_response", "tool_calls", "tool_call_id"} {
		if n.field(key) != nil {
			return true
		}
	}
	return false
}

// nativeResultOf reports whether id names one of calls and result, what the tool
// answered, refers to no tool but one that stays: a tool that searches tools
// answers with the names of those it found.
func nativeResultOf(id, result *nativeNode, protocol models.NativeProtocol, stays retained, calls map[string]bool) bool {
	if !nativeCallID(id) || !calls[id.text] {
		return false
	}
	if result != nil && result.kind == '"' {
		return true
	}
	return !nativeSequence(result, false, func(part *nativeNode) bool {
		if protocol == models.NativeMessages && part.field("type").str() == "tool_reference" {
			return stays.namesRemoved(part) || nativeUnresolvedFunction(part.field("tool_name"), stays.functions)
		}
		return !nativeNonToolPart(part, protocol)
	})
}

// nativeCallID reports whether id can be told from every other id. The JSON reader
// puts U+FFFD in place of what is no valid text, so two ids that differ there read
// the same.
func nativeCallID(id *nativeNode) bool {
	return id.str() != "" && !strings.ContainsRune(id.text, utf8.RuneError)
}

func rememberNativeCall(calls map[string]bool, id *nativeNode) {
	if nativeCallID(id) {
		calls[id.text] = true
	}
}

// nativeQuestion stands before the id of a question whether a server may be called, to
// tell it from the id of a call.
const nativeQuestion = "mcp_approval_request\x00"

func rememberNativeQuestion(calls map[string]bool, id *nativeNode) {
	if nativeCallID(id) {
		calls[nativeQuestion+id.text] = true
	}
}

// nativeSet reports whether n is there and not null.
func nativeSet(n *nativeNode) bool { return n != nil && n.kind != 'n' }

// nativeStoredCalls adds the calls of the stored response that previous names to
// calls: those to a tool that stays. It is false for a response that the gateway does
// not have.
func nativeStoredCalls(previous *nativeNode, stays retained, calls map[string]bool, stored func(id string) []byte) bool {
	if previous.str() == "" || stored == nil {
		return false
	}
	response, err := parseNative(context.Background(), stored(previous.text))
	if err != nil {
		return false
	}
	return !nativeSequence(response.field("output"), false, func(item *nativeNode) bool {
		switch item.field("type").str() {
		case "function_call", "custom_tool_call":
			if !nativeUnresolvedFunction(item.field("name"), stays.functions) {
				rememberNativeCall(calls, item.field("call_id"))
			}
		case "mcp_approval_request":
			if !stays.removed["mcp:"+item.field("server_label").str()] {
				rememberNativeQuestion(calls, item.field("id"))
			}
		}
		return false
	})
}

func nativeContent(n *nativeNode, protocol models.NativeProtocol, stays retained, calls map[string]bool) bool {
	if n != nil && n.kind == '"' {
		return false
	}
	return nativeSequence(n, false, func(part *nativeNode) bool {
		if protocol == models.NativeMessages {
			switch part.field("type").str() {
			case "tool_result":
				return nativeOtherReferenceFields(part) || stays.namesRemoved(part) ||
					!nativeResultOf(part.field("tool_use_id"), part.field("content"), protocol, stays, calls)
			case "tool_use":
				rememberNativeCall(calls, part.field("id"))
				return nativeReferenceFields(part) || nativeUnresolvedFunction(part.field("name"), stays.functions)
			}
			if known, ok := stays.providerBlock(part, calls); known {
				return !ok
			}
		}
		return nativeReferenceFields(part) || !nativeNonToolPart(part, protocol)
	})
}

func nativeOnlyFields(n *nativeNode, allowed ...string) bool {
	if n == nil || n.kind != '{' {
		return false
	}
	for _, key := range n.keys {
		found := false
		for _, want := range allowed {
			found = found || key == want
		}
		if !found {
			return false
		}
	}
	return true
}

func nativeChoice(protocol models.NativeProtocol, choice *nativeNode, stays retained) bool {
	functions := stays.functions
	if protocol == models.NativeResponses {
		if choice.kind == '"' {
			// A retained Function can satisfy the required tool-call obligation.
			if choice.text == "required" {
				return len(functions) == 0
			}
			return choice.text != "auto" && choice.text != "none"
		}
		switch choice.field("type").str() {
		case "function", "custom":
			return !nativeOnlyFields(choice, "type", "name") || nativeUnresolvedFunction(choice.field("name"), functions)
		case "mcp":
			return !nativeOnlyFields(choice, "type", "server_label", "name") || !stays.builtins["mcp:"+choice.field("server_label").str()]
		}
		return true
	}
	if !nativeOnlyFields(choice, "type", "name", "disable_parallel_tool_use") {
		return true
	}
	if parallel := choice.field("disable_parallel_tool_use"); parallel != nil && parallel.kind != 't' && parallel.kind != 'f' {
		return true
	}
	switch choice.field("type").str() {
	case "tool":
		return nativeUnresolvedFunction(choice.field("name"), functions)
	case "any":
		return choice.field("name") != nil || len(functions) == 0
	case "auto", "none":
		return choice.field("name") != nil
	default:
		return true
	}
}

func nativeGeminiChoice(cfg *nativeNode, functions map[string]bool) bool {
	if !nativeOnlyFields(cfg, "functionCallingConfig", "function_calling_config") {
		return true
	}
	call, ambiguous := nativeAlias(cfg, "functionCallingConfig", "function_calling_config")
	if ambiguous {
		return true
	}
	if call == nil {
		return false
	}
	if !nativeOnlyFields(call, "mode", "allowedFunctionNames", "allowed_function_names") {
		return true
	}
	mode := call.field("mode")
	if mode != nil {
		switch mode.str() {
		case "AUTO", "NONE", "ANY", "VALIDATED":
		default:
			return true
		}
	}
	names, ambiguous := nativeAlias(call, "allowedFunctionNames", "allowed_function_names")
	if ambiguous {
		return true
	}
	if names == nil {
		return mode.str() == "ANY" || mode.str() == "VALIDATED"
	}
	if names.kind != '[' || len(names.children) == 0 {
		return true
	}
	for _, name := range names.children {
		if nativeUnresolvedFunction(name, functions) {
			return true
		}
	}
	return false
}
