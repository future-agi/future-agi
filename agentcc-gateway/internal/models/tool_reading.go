package models

import (
	"bytes"
	"encoding/json"
	"math"
	"strings"
	"unicode"
)

// A tools entry that is no plain function goes to the provider with the caller's bytes
// (Tool.Raw). Most providers read its members under their exact names, some in any letter
// case. A rule on tools asks what each of them would read.

// Where a rule on tools holds, such an entry, its function and its custom part can each have
// up to MaxToolMembers members, and a request up to MaxToolsMembers in all of its entries, an
// entry counting as one itself. The largest entry that a provider documents has about twenty
// members, and the longest list ten thousand entries.
const (
	MaxToolMembers  = 200
	MaxToolsMembers = 200_000
)

// ToolReader reads the tools of one request for a rule on tools, up to these limits. Its zero
// value is ready.
type ToolReader struct {
	read int // entries and members so far
}

// ToolReading is a tool as one kind of provider reads it. It has the names that the entry
// gives, so that a rule can ask for each of them without reading the entry again.
type ToolReading struct {
	Tool
	custom *customPart // of a custom tool, nil without one
	name   string      // the member "name" of a custom tool, which Anthropic's form has
	only   string      // the only member: {"google_search":{}}
}

// customPart is the member "custom" of an entry. Its description can be long and few ask for it.
type customPart struct {
	name                string
	description, format json.RawMessage
}

// toolMembers are the members that say which tool an entry is, by their folded names, and
// describedMembers those that say it within function and custom.
var (
	toolMembers      = map[string]string{foldName("type"): "type", foldName("function"): "function", foldName("custom"): "custom", foldName("name"): "name"}
	describedMembers = map[string]string{foldName("name"): "name", foldName("description"): "description"}
)

// Offered is the request's OfferedTools. ok is false, too, when those in Extra are too many.
func (r *ToolReader) Offered(req *ChatCompletionRequest) (tools []Tool, ok bool) {
	for key, list := range req.Extra {
		if (strings.EqualFold(key, "tools") || strings.EqualFold(key, "functions")) && !r.count(list) {
			return req.Tools, false
		}
	}
	return req.OfferedTools()
}

// count counts a list of entries. It is false when they are too many.
func (r *ToolReader) count(list json.RawMessage) bool {
	if list = bytes.TrimSpace(list); len(list) == 0 || list[0] != '[' {
		return true // OfferedTools cannot read it
	}
	for _, at := range jsonValues(list) {
		r.read++
		if list[at.from] == '{' {
			for range jsonValues(list[at.from:at.to]) {
				if r.read++; r.read > MaxToolsMembers {
					return false
				}
			}
		}
		if r.read > MaxToolsMembers {
			return false
		}
	}
	return true
}

// Read is the tools that a provider can read in the entry: one, or two when a member that
// names the tool is written in other letters, such as "Type": under the exact names first,
// then in any letters. A plain function has one, since the provider gets it as the gateway
// writes it. clear is false when nobody can say which tool it is: some member stands there
// twice, in the same or in other letters, or there are more than the limits allow.
func (r *ToolReader) Read(t Tool) (readings []ToolReading, clear bool) {
	if len(t.Raw) == 0 {
		return []ToolReading{{Tool: t}}, true
	}
	entry, clear := r.object(t.Raw, toolMembers)
	part := func(entry toolObject, name string) toolObject {
		object, once := r.object(entry.member(name), describedMembers)
		clear = clear && once
		return object
	}
	function, custom := part(entry, "function"), part(entry, "custom")
	if !entry.other() && !function.other() && !custom.other() {
		return []ToolReading{t.named(entry, custom)}, clear
	}
	exact := entry.tool(function)
	exact.Raw, exact.AllowedCallers = t.Raw, t.AllowedCallers
	readings = append(readings, exact.named(entry, custom))
	if entry.other() {
		entry = entry.inExactLetters()
		function, custom = part(entry, "function"), part(entry, "custom")
	}
	function, custom = function.inExactLetters(), custom.inExactLetters()
	loose := entry.tool(function)
	loose.Raw, loose.AllowedCallers = entry.bytes(function, custom), t.AllowedCallers
	return append(readings, loose.named(entry, custom)), clear
}

// object is the members of raw, none when it is no object or has too many. clear is false
// for the latter, and when a member stands there twice.
func (r *ToolReader) object(raw json.RawMessage, known map[string]string) (object toolObject, clear bool) {
	if len(raw) == 0 || raw[0] != '{' {
		return nil, true
	}
	left := MaxToolsMembers - r.read - 1
	if left < 0 {
		return nil, false
	}
	object, more := readObject(raw, min(left, MaxToolMembers))
	r.read += 1 + len(object)
	if more {
		return nil, false
	}
	clear = true
	seen := make(map[string]bool, len(object))
	for i := range object {
		m := &object[i]
		fold := foldName(m.name)
		clear = clear && !seen[fold]
		seen[fold] = true
		if m.exact = m.name; known[fold] != "" {
			m.exact = known[fold]
		}
	}
	return object, clear
}

// named is the tool with the names that its entry gives.
func (t Tool) named(entry, custom toolObject) ToolReading {
	reading := ToolReading{Tool: t, only: entry.only()}
	if t.Type != ToolTypeCustom {
		return reading
	}
	reading.name = nameText(entry.member("name"))
	if raw := entry.member("custom"); len(raw) > 0 && raw[0] == '{' {
		reading.custom = &customPart{nameText(custom.member("name")), custom.member("description"), custom.member("format")}
	}
	return reading
}

// reading is what a provider reads under the exact names of the members.
func (t Tool) reading() ToolReading {
	if len(t.Raw) == 0 || t.IsFunction() || t.Type != "" && t.Type != "function" && t.Type != ToolTypeCustom {
		return ToolReading{Tool: t} // its function or its type names it
	}
	entry, _ := readObject(t.Raw, math.MaxInt)
	custom, _ := readObject(entry.member("custom"), math.MaxInt)
	return t.named(entry, custom)
}

// toolObject is the members of a JSON object, in their order.
type toolObject []toolMember

type toolMember struct {
	name  string // as it is written
	exact string // the name that a provider knows it by which reads it in any letters
	value json.RawMessage
}

// readObject is the members of raw, up to most; more is true when it has others.
func readObject(raw json.RawMessage, most int) (object toolObject, more bool) {
	if raw = bytes.TrimSpace(raw); len(raw) == 0 || raw[0] != '{' {
		return nil, false
	}
	for name, at := range jsonValues(raw) {
		if len(object) == most {
			return object, true
		}
		object = append(object, toolMember{name: string(name), value: json.RawMessage(raw[at.from:at.to:at.to])})
	}
	return object, false
}

// member is the value of a member, the last one of a name that repeats.
func (o toolObject) member(name string) json.RawMessage {
	for i := len(o) - 1; i >= 0; i-- {
		if o[i].name == name {
			return o[i].value
		}
	}
	return nil
}

// only is the name of the only member, "" when there is another one.
func (o toolObject) only() string {
	for i := range o {
		if o[i].name != o[0].name {
			return ""
		}
	}
	if len(o) == 0 {
		return ""
	}
	return o[0].name
}

// other reports a member that is known in other letters.
func (o toolObject) other() bool {
	for i := range o {
		if o[i].name != o[i].exact {
			return true
		}
	}
	return false
}

func (o toolObject) inExactLetters() toolObject {
	exact := make(toolObject, len(o))
	for i, m := range o {
		exact[i] = toolMember{m.exact, m.exact, m.value}
	}
	return exact
}

// bytes is the entry o with its function and its custom part.
func (o toolObject) bytes(function, custom toolObject) json.RawMessage {
	var all bytes.Buffer
	all.WriteByte('{')
	for i, m := range o {
		if i > 0 {
			all.WriteByte(',')
		}
		name, _ := json.Marshal(m.name)
		all.Write(name)
		all.WriteByte(':')
		switch {
		case m.name == "function" && function != nil:
			all.Write(function.bytes(nil, nil))
		case m.name == "custom" && custom != nil:
			all.Write(custom.bytes(nil, nil))
		default:
			all.Write(m.value)
		}
	}
	all.WriteByte('}')
	return all.Bytes()
}

// tool is the type and the function that the entry o declares.
func (o toolObject) tool(function toolObject) Tool {
	t := Tool{Type: jsonText(o.member("type")), Function: ToolFunction{
		Name: jsonText(function.member("name")), Description: jsonText(function.member("description")), Parameters: function.member("parameters"),
	}}
	if strict := function.member("strict"); strict != nil {
		_ = json.Unmarshal(strict, &t.Function.Strict)
	}
	return t
}

// jsonText is the text that raw is, "" for another value.
func jsonText(raw json.RawMessage) (text string) {
	if len(raw) > 0 && raw[0] == '"' {
		_ = json.Unmarshal(raw, &text)
	}
	return text
}

// nameText is jsonText, "" for a blank one.
func nameText(raw json.RawMessage) string {
	if text := jsonText(raw); strings.TrimSpace(text) != "" {
		return text
	}
	return ""
}

// foldName is the same for two names exactly when strings.EqualFold holds for them, which is
// how encoding/json matches a member to a field: each character becomes the smallest one that
// folds to it.
func foldName(name string) string {
	return strings.Map(func(r rune) rune {
		for {
			next := unicode.SimpleFold(r)
			if next <= r {
				return next
			}
			r = next
		}
	}, name)
}
