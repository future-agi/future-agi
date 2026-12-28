package models

import (
	"bytes"
	"encoding/json"
	"fmt"
	"maps"
	"slices"
	"strings"
)

// OpenAI's chat format writes a function call in two ways: in tool_calls, and
// in the legacy function_call, one per message and without an id. A request
// offers functions the same two ways: in tools, and in the legacy functions.
// Whatever reads calls or offers reads them here, so a check, a log or a bill
// cannot see one form and miss the other. The calls of custom tools are here too:
// their Arguments are free text (ToolTypeCustom).

// FunctionCalls is every function call m makes, in either form. The entries
// point into m, so writing one changes the message (CloneCalls first when m
// is shared). A legacy call with no name and no arguments, as some providers
// send beside plain text, is no call.
func (m *Message) FunctionCalls() []*FunctionCall {
	if !m.HasCalls() {
		return nil
	}
	calls := make([]*FunctionCall, 0, len(m.ToolCalls)+1)
	for i := range m.ToolCalls {
		calls = append(calls, &m.ToolCalls[i].Function)
	}
	if m.hasLegacyCall() {
		calls = append(calls, m.FunctionCall)
	}
	return calls
}

// HasCalls reports whether m makes a function call, in either form.
func (m *Message) HasCalls() bool { return len(m.ToolCalls) > 0 || m.hasLegacyCall() }

func (m *Message) hasLegacyCall() bool {
	return m.FunctionCall != nil && *m.FunctionCall != (FunctionCall{})
}

// CloneCalls gives m its own copy of its calls, so a rewrite of them does not
// reach the message m was copied from.
func (m *Message) CloneCalls() {
	m.ToolCalls = slices.Clone(m.ToolCalls)
	if m.FunctionCall != nil {
		call := *m.FunctionCall
		m.FunctionCall = &call
	}
}

// NormalizeLegacyFunctionCalls returns a copy of msgs with legacy assistant
// function_call entries rewritten into tool_calls and legacy function-role
// messages rewritten into tool-role messages paired by a synthetic call ID.
// When msgs contains neither, it returns msgs unchanged without allocating.
func NormalizeLegacyFunctionCalls(msgs []Message) []Message {
	needed := false
	for i := range msgs {
		if msgs[i].hasLegacyCall() || msgs[i].Role == "function" {
			needed = true
			break
		}
	}
	if !needed {
		return msgs
	}
	usedIDs := make(map[string]struct{})
	for i := range msgs {
		for _, tc := range msgs[i].ToolCalls {
			if tc.ID != "" {
				usedIDs[tc.ID] = struct{}{}
			}
		}
		if msgs[i].ToolCallID != "" {
			usedIDs[msgs[i].ToolCallID] = struct{}{}
		}
	}
	nextNum := 1
	nextID := func() string {
		for {
			id := fmt.Sprintf("call_legacy_%d", nextNum)
			nextNum++
			if _, exists := usedIDs[id]; !exists {
				usedIDs[id] = struct{}{}
				return id
			}
		}
	}

	out := make([]Message, len(msgs))
	pendingByName := make(map[string][]string)
	var pendingAll []string
	for i, m := range msgs {
		if m.hasLegacyCall() {
			id := nextID()
			call := *m.FunctionCall
			m.ToolCalls = append(slices.Clip(m.ToolCalls), ToolCall{
				ID:       id,
				Type:     "function",
				Function: call,
			})
			m.FunctionCall = nil
			pendingByName[call.Name] = append(pendingByName[call.Name], id)
			pendingAll = append(pendingAll, id)
		}
		if m.Role == "function" {
			m.Role = "tool"
			if m.ToolCallID == "" {
				if ids := pendingByName[m.Name]; len(ids) > 0 {
					m.ToolCallID = ids[0]
					pendingByName[m.Name] = ids[1:]
					pendingAll = removeFirstString(pendingAll, m.ToolCallID)
				} else if len(pendingAll) > 0 {
					m.ToolCallID = pendingAll[0]
					pendingAll = pendingAll[1:]
				} else {
					m.ToolCallID = nextID()
				}
			}
		}
		out[i] = m
	}
	return out
}

func removeFirstString(s []string, target string) []string {
	for i, v := range s {
		if v == target {
			return append(s[:i], s[i+1:]...)
		}
	}
	return s
}

// CallBytes is the length of the names and arguments of the function calls d
// carries, in either form. It is 0 when d carries no part of a call.
func (d *Delta) CallBytes() int {
	n := 0
	for i := range d.ToolCalls {
		if f := d.ToolCalls[i].Function; f != nil {
			n += len(f.Name) + len(f.Arguments)
		}
	}
	if f := d.FunctionCall; f != nil {
		n += len(f.Name) + len(f.Arguments)
	}
	return n
}

// OfferedTools is every tool the request offers the model: its tools, then
// each of its legacy functions as a function tool with only its name. A
// function that writes its name more than once, in any letter case, is listed
// under each name, because the gateway does not know which one its provider
// reads. tools and functions are read under a key in any letter case, because
// the Extra of another route's request may hold one as it came. ok is false
// when one of them cannot be read; tools then holds the rest.
func (r *ChatCompletionRequest) OfferedTools() (tools []Tool, ok bool) {
	tools, ok = r.Tools, true
	for _, key := range slices.Sorted(maps.Keys(r.Extra)) {
		if raw := bytes.TrimSpace(r.Extra[key]); len(raw) == 0 || bytes.Equal(raw, []byte("null")) {
			continue
		}
		var more []Tool
		readable := true
		switch {
		case strings.EqualFold(key, "tools"):
			readable = json.Unmarshal(r.Extra[key], &more) == nil
		case strings.EqualFold(key, "functions"):
			more, readable = legacyFunctions(r.Extra[key])
		}
		// Clip keeps the append off the request's own tools.
		tools, ok = append(slices.Clip(tools), more...), ok && readable
	}
	return tools, ok
}

func legacyFunctions(raw json.RawMessage) (tools []Tool, ok bool) {
	var functions []json.RawMessage
	if json.Unmarshal(raw, &functions) != nil {
		return nil, false
	}
	ok = true
	for _, function := range functions {
		names := memberNames(function)
		ok = ok && len(names) > 0
		for _, name := range names {
			tools = append(tools, Tool{Type: "function", Function: ToolFunction{Name: name}})
		}
	}
	return tools, ok
}

// memberNames is each value of the object's "name" members, whatever their
// letter case. It is nil when object is not one, or a name is not a text.
func memberNames(object json.RawMessage) []string {
	dec := json.NewDecoder(bytes.NewReader(object))
	if open, err := dec.Token(); err != nil || open != json.Delim('{') {
		return nil
	}
	var names []string
	for dec.More() {
		key, err := dec.Token()
		if err != nil {
			return nil
		}
		var value json.RawMessage
		if dec.Decode(&value) != nil {
			return nil
		}
		if k, _ := key.(string); !strings.EqualFold(k, "name") {
			continue
		}
		var name string
		if json.Unmarshal(value, &name) != nil || strings.TrimSpace(name) == "" {
			return nil
		}
		names = append(names, name)
	}
	return names
}
