package models

import (
	"bytes"
	"encoding/json"
	"slices"
	"strings"
)

// ToolTypeCustom is the type of a custom tool of OpenAI, which takes free text
// instead of JSON arguments, and of its calls.
//
// A custom call is written {"type":"custom","custom":{"name":...,"input":...}} on
// the wire only. In ToolCall and ToolCallDelta it has its name and its input in
// Function, as a function call has its name and its arguments. So whatever reads
// calls (a guardrail, the tool policy, the log, a token count) reads custom ones
// too, and cannot forget them. The one difference is that Arguments need not be
// JSON; what needs JSON asks IsCustom first.
const ToolTypeCustom = "custom"

// IsCustom reports whether c is a call of a custom tool.
func (c ToolCall) IsCustom() bool { return c.Type == ToolTypeCustom }

type customCall struct {
	Name  string `json:"name"`
	Input string `json:"input"`
}

// readCustomCall reads the member "custom" of a call. A host can write anything there, so
// what is no text stays as it was written; ok is false when it is no object.
func readCustomCall(raw json.RawMessage) (call customCall, ok bool) {
	var members map[string]json.RawMessage
	if json.Unmarshal(raw, &members) != nil || members == nil {
		return customCall{}, false
	}
	text := func(member json.RawMessage) (s string) {
		if json.Unmarshal(member, &s) != nil {
			return string(member)
		}
		return s
	}
	return customCall{Name: text(members["name"]), Input: text(members["input"])}, true
}

// UnmarshalJSON reads a custom call into the fields of a function call.
func (c *ToolCall) UnmarshalJSON(data []byte) error {
	type fields ToolCall
	var w struct {
		fields
		Custom json.RawMessage `json:"custom"`
	}
	if err := json.Unmarshal(data, &w); err != nil {
		return err
	}
	*c = ToolCall(w.fields)
	if c.IsCustom() || c.Type == "" && c.Function == (FunctionCall{}) {
		if custom, ok := readCustomCall(w.Custom); ok {
			c.Type, c.Function = ToolTypeCustom, FunctionCall{Name: custom.Name, Arguments: custom.Input}
		}
	}
	return nil
}

// MarshalJSON writes a custom call as OpenAI does.
func (c ToolCall) MarshalJSON() ([]byte, error) {
	if !c.IsCustom() {
		type fields ToolCall
		return marshalAsWritten(fields(c))
	}
	return marshalAsWritten(struct {
		ID           string          `json:"id"`
		Type         string          `json:"type"`
		Custom       customCall      `json:"custom"`
		ExtraContent json.RawMessage `json:"extra_content,omitempty"`
	}{c.ID, c.Type, customCall{c.Function.Name, c.Function.Arguments}, c.ExtraContent})
}

// customCallDelta omits the name as FunctionCallDelta does.
type customCallDelta struct {
	Name  string `json:"name,omitempty"`
	Input string `json:"input"`
}

// UnmarshalJSON reads a part of a custom call into the fields of a function call.
func (d *ToolCallDelta) UnmarshalJSON(data []byte) error {
	type fields ToolCallDelta
	var w struct {
		fields
		CustomPart json.RawMessage `json:"custom"`
	}
	if err := json.Unmarshal(data, &w); err != nil {
		return err
	}
	*d = ToolCallDelta(w.fields)
	if d.Type == ToolTypeCustom || d.Type == "" && d.Function == nil {
		if custom, ok := readCustomCall(w.CustomPart); ok {
			d.Custom, d.Function = true, &FunctionCallDelta{Name: custom.Name, Arguments: custom.Input}
		}
	}
	return nil
}

// MarshalJSON writes a part of a custom call as OpenAI does.
func (d ToolCallDelta) MarshalJSON() ([]byte, error) {
	if !d.Custom || d.Function == nil {
		type fields ToolCallDelta
		return marshalAsWritten(fields(d))
	}
	return marshalAsWritten(struct {
		Index        int             `json:"index"`
		ID           string          `json:"id,omitempty"`
		Type         string          `json:"type,omitempty"`
		Custom       customCallDelta `json:"custom"`
		ExtraContent json.RawMessage `json:"extra_content,omitempty"`
	}{d.Index, d.ID, d.Type, customCallDelta{d.Function.Name, d.Function.Arguments}, d.ExtraContent})
}

// marshalAsWritten leaves <, > and & as they are: the encoder that asked for the
// value escapes them when it is one that does.
func marshalAsWritten(v any) ([]byte, error) {
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(v); err != nil {
		return nil, err
	}
	return bytes.TrimSuffix(buf.Bytes(), []byte("\n")), nil
}

// UsesCustomTools reports whether r offers a custom tool or has a call of one in its
// history.
func (r *ChatCompletionRequest) UsesCustomTools() bool {
	return r != nil && (HasCustomTool(r.Tools) ||
		slices.ContainsFunc(r.Messages, func(m Message) bool { return slices.ContainsFunc(m.ToolCalls, ToolCall.IsCustom) }))
}

// HasCustomTool reports whether one of tools is a custom one in OpenAI's form.
func HasCustomTool(tools []Tool) bool {
	return slices.ContainsFunc(tools, func(t Tool) bool { _, ok := t.Custom(); return ok })
}

// CustomTool is what a tools entry {"type":"custom","custom":{...}} declares.
type CustomTool struct {
	Name        string
	Description string
	Format      json.RawMessage // the text or grammar its input has
}

// Custom is the custom tool that the entry declares in OpenAI's form; ok is false
// for every other entry. The entry goes to the provider with the caller's bytes,
// so its members are read as the provider reads them: under their exact names, the
// last one of a name that repeats.
func (t Tool) Custom() (tool CustomTool, ok bool) {
	if t.Type != ToolTypeCustom {
		return CustomTool{}, false
	}
	var entry, custom map[string]json.RawMessage
	if json.Unmarshal(t.Raw, &entry) != nil || json.Unmarshal(entry["custom"], &custom) != nil || custom == nil {
		return CustomTool{}, false
	}
	return CustomTool{Name: memberText(custom, "name"), Description: memberText(custom, "description"), Format: custom["format"]}, true
}

// OwnName is the name that the application gave the tool: a function's, or that of
// a custom tool in OpenAI's form or in Anthropic's ({"type":"custom","name":...}).
// It is "" for a tool that the provider runs itself. Of an entry with several names it is
// the one that goes with its type (ContradictsItsType).
func (t Tool) OwnName() string {
	if t.Type != ToolTypeCustom {
		return t.Function.Name
	}
	if custom, ok := t.Custom(); ok {
		return custom.Name
	}
	return t.memberName()
}

// memberName is the entry's own member "name", which Anthropic's form has.
func (t Tool) memberName() string {
	var entry map[string]json.RawMessage
	_ = json.Unmarshal(t.Raw, &entry)
	return memberText(entry, "name")
}

// twoNames reports a custom tool that has a name in both forms, and not the same:
// which of them counts is for the provider to say.
func (t Tool) twoNames() bool {
	custom, ok := t.Custom()
	name := t.memberName()
	return ok && custom.Name != "" && name != "" && custom.Name != name
}

// memberText is the text of a member, "" when it is missing or no text.
func memberText(object map[string]json.RawMessage, name string) string {
	var text string
	if json.Unmarshal(object[name], &text) != nil || strings.TrimSpace(text) == "" {
		return ""
	}
	return text
}
