package models

import (
	"bytes"
	"encoding/json"
	"strconv"
	"strings"
)

// ReservedMetadataKey is the key the gateway alone writes, with its own
// accounting in it: the cost, the latency and the number of checks left out
// of a request. Credits and SDKs read it, so an upstream must never supply
// one. Wherever the gateway relays or decodes what an upstream sent, the key
// is removed at any depth, in any case and however it is escaped; a native
// relay keeps it only inside a tool call's input, the model's own output (see
// StripReservedKeysKeepingToolInputs).
const ReservedMetadataKey = "agentcc_metadata"

// MentionsReservedKey reports whether b holds the letters of
// ReservedMetadataKey in any case, as written or once its \uXXXX escapes are
// read (hex digits in either case): every spelling a JSON key of that name can
// take. It is a cheap filter: what it says no to holds no such key.
func MentionsReservedKey(b []byte) bool {
	if containsFold(b, ReservedMetadataKey) {
		return true
	}
	return bytes.Contains(b, []byte(`\u`)) && containsFold(unescapeASCII(b), ReservedMetadataKey)
}

// StripReservedKeys returns payload, one JSON value, without any object
// member whose key reads as ReservedMetadataKey, at any depth: in the value's
// own members, in nested objects and in the objects of arrays. Every such
// member is removed, a key written twice included. Everything else keeps its
// bytes and its order, whitespace included.
//
// changed reports whether a member was removed; when it is false, out is
// payload itself. readable is false when payload is not one valid JSON value;
// out is then payload too.
func StripReservedKeys(payload []byte) (out []byte, changed, readable bool) {
	return stripReservedKeys(payload, false)
}

// StripReservedKeysKeepingToolInputs is StripReservedKeys for a reply a
// native relay sends on as the upstream wrote it: the key is removed at any
// depth (the top level, nested objects, usage and metadata objects), except
// inside the input of a tool call the model made. That input is the model's
// output, relayed byte for byte, and no accounting reads it: the usage and
// cost the gateway records come from the reply's own usage members, never
// from a tool call. A tool call's input is, and is only:
//   - an Anthropic tool_use block's input: the "input" member of an object
//     whose own "type" is "tool_use" (a message's content, a streamed
//     content_block);
//   - a Responses function_call item's arguments: the "arguments" member of
//     an object whose own "type" is "function_call";
//   - a GenAI functionCall's args: the "args" member of an object held under
//     a member named functionCall;
//   - an OpenAI function call's arguments: the "arguments" member of the
//     function member of an item of a tool_calls array, or of the
//     function_call member of a message or a delta. A function or
//     function_call member anywhere else is not a call.
//
// Member names and type values match exactly, as written or once their
// escapes are read. Arguments written as a JSON string (as OpenAI and the
// Responses API write them) are a string, which no walk looks inside anyway.
// Nothing at or under a usage, usageMetadata, usage_metadata or metadata
// member (in any case, as Go's decoder reads a key) is a tool call's input:
// an object there that claims a tool type is cleaned like any other, so an
// accounting carrier never keeps the key. Nor is anything at or under a tools
// or functions member: those are tool definitions (a schema and its
// examples), never a call the model made.
func StripReservedKeysKeepingToolInputs(payload []byte) (out []byte, changed, readable bool) {
	return stripReservedKeys(payload, true)
}

// stripReservedKeys is StripReservedKeys, or, with keepToolInputs,
// StripReservedKeysKeepingToolInputs.
func stripReservedKeys(payload []byte, keepToolInputs bool) (out []byte, changed, readable bool) {
	if !json.Valid(payload) {
		return payload, false, false
	}
	w := walker{b: payload, keepToolInputs: keepToolInputs}
	if keepToolInputs {
		w.toolCalls = toolCallObjects(payload)
	}
	start := skipSpace(payload, 0)
	buf := make([]byte, 0, len(payload))
	buf = append(buf, payload[:start]...)
	buf, end, removed := w.value(start, buf, held{})
	if !removed {
		return payload, false, true
	}
	return append(buf, payload[end:]...), true, true
}

// toolInput names a tool call's input (see
// StripReservedKeysKeepingToolInputs): by marks the object as a tool call (a
// "type" value, or the member the object is held under), and input is the
// member of that object that holds its input.
type toolInput struct {
	by, input string
}

// toolCallTypes are the "type" values that make an object a tool call the
// model made: an Anthropic tool_use block and a Responses function_call item.
var toolCallTypes = []toolInput{{"tool_use", "input"}, {"function_call", "arguments"}}

// accountingMembers name the members that carry a reply's usage or the
// gateway's metadata. Read in any case: Go's decoder matches a key that way.
var accountingMembers = []string{"usage", "usageMetadata", "usage_metadata", "metadata"}

// toolDefinitions name the members that hold tool definitions, matched
// exactly: no tool call's input is found under them.
var toolDefinitions = []string{"tools", "functions"}

// toolCallObjects returns, for every object in b (valid JSON) whose own
// "type" member is a string naming a tool call (see toolCallTypes), the
// offset of its opening brace and the member that holds its input. With
// "type" written twice, the last decides, whatever its value (a number, an
// object), as a decoder that keeps the last of a key written twice reads it.
// It is one pass over b, whatever the nesting, so a walk that looks an object
// up by its offset stays linear.
func toolCallObjects(b []byte) map[int]string {
	type frame struct {
		start   int  // the offset of an object's brace; -1 for an array
		wantKey bool // the next string in the object is a member's key
		isType  bool // the member being read is named "type"
	}
	var found map[int]string
	var stack []frame
	for i := 0; i < len(b); {
		switch b[i] {
		case '{':
			stack = append(stack, frame{start: i, wantKey: true})
		case '[':
			stack = append(stack, frame{start: -1})
		case '}', ']':
			stack = stack[:len(stack)-1]
		case ':':
			top := &stack[len(stack)-1]
			if top.isType {
				// A "type" written again, with any value, undoes the last.
				delete(found, top.start)
			}
			top.wantKey = false
		case ',':
			if top := &stack[len(stack)-1]; top.start >= 0 {
				top.wantKey, top.isType = true, false
			}
		case '"':
			end := stringEnd(b, i)
			if n := len(stack); n > 0 && stack[n-1].start >= 0 {
				top := &stack[n-1]
				switch {
				case top.wantKey:
					top.isType = keyNamed(b[i:end], false, "type")
				case top.isType:
					delete(found, top.start)
					for _, tool := range toolCallTypes {
						if keyNamed(b[i:end], false, tool.by) {
							if found == nil {
								found = map[int]string{}
							}
							found[top.start] = tool.input
							break
						}
					}
				}
			}
			i = end
			continue
		}
		i++
	}
	return found
}

// keyNamed reports whether raw, a JSON string with its quotes, reads as one of
// names once its escapes are read: exactly, or in any case when fold is true.
func keyNamed(raw []byte, fold bool, names ...string) bool {
	text := raw[1 : len(raw)-1]
	if bytes.IndexByte(text, '\\') >= 0 {
		var s string
		if json.Unmarshal(raw, &s) != nil {
			return false
		}
		text = []byte(s)
	}
	for _, name := range names {
		if string(text) == name || (fold && bytes.EqualFold(text, []byte(name))) {
			return true
		}
	}
	return false
}

// withoutReservedKeys is data without the reserved key at any depth, for a
// decoder of an upstream's response: data itself when it names no such key
// or is not valid JSON (the decoder then reports it).
func withoutReservedKeys(data []byte) []byte {
	if !MentionsReservedKey(data) {
		return data
	}
	if out, changed, readable := StripReservedKeys(data); readable && changed {
		return out
	}
	return data
}

// The functions below walk JSON that json.Valid has accepted, so each may
// take the next byte to be what valid JSON puts there.

// walker walks one JSON value, b, writing it out without its reserved
// members.
type walker struct {
	b []byte
	// keepToolInputs keeps the input of a tool call whole (see
	// StripReservedKeysKeepingToolInputs).
	keepToolInputs bool
	// toolCalls maps the offset of the opening brace of each object that is a
	// tool call to the member holding its input (see toolCallObjects); nil
	// unless keepToolInputs.
	toolCalls map[int]string
}

// held is where the value being walked sits. It is always the zero value
// unless the walker keeps tool inputs.
type held struct {
	// keep: the value is a tool call's input, or inside one; nothing in it
	// is removed.
	keep bool
	// input: the value is a function call (a functionCall, or an assistant's
	// function or function_call), and input names its member that holds the
	// call's input.
	input string
	// accounting: the value is held under a member named in
	// accountingMembers or toolDefinitions, or inside one; no tool call's
	// input is found there.
	accounting bool
	// call names the member of this value that holds an assistant's function
	// call: "function" in an item of a tool_calls array, "function_call" in a
	// message or a delta.
	call string
	// calls: the value is held under a member named tool_calls.
	calls bool
}

// member is where the value of the member named name (a JSON string with its
// quotes) sits, in an object that sits at h; toolCallInput names the member
// holding that object's input when the object is a tool call by its type.
func (w *walker) member(h held, toolCallInput string, name []byte) held {
	switch {
	case !w.keepToolInputs, h.keep:
		return h
	case h.accounting, keyNamed(name, true, accountingMembers...), keyNamed(name, false, toolDefinitions...):
		return held{accounting: true}
	case toolCallInput != "" && keyNamed(name, false, toolCallInput),
		h.input != "" && keyNamed(name, false, h.input):
		return held{keep: true}
	case keyNamed(name, false, "functionCall"):
		return held{input: "args"}
	case h.call != "" && keyNamed(name, false, h.call):
		return held{input: "arguments"}
	case keyNamed(name, false, "message", "delta"):
		return held{call: "function_call"}
	}
	return held{calls: keyNamed(name, false, "tool_calls")}
}

// value appends the value that starts at b[i], sitting at h, to out, without
// its reserved members, and returns out, the index just past the value and
// whether a member was removed.
func (w *walker) value(i int, out []byte, h held) ([]byte, int, bool) {
	b := w.b
	switch b[i] {
	case '{':
		return w.object(i, out, h)
	case '[':
		return w.array(i, out, h)
	case '"':
		end := stringEnd(b, i)
		return append(out, b[i:end]...), end, false
	}
	end := i
	for end < len(b) && !endsScalar(b[end]) {
		end++
	}
	return append(out, b[i:end]...), end, false
}

// object is value for the object that starts at b[i]. A member is written
// with the whitespace before it and after its value; a removed one takes its
// own with it, and the commas between the members kept are written again.
func (w *walker) object(i int, out []byte, h held) ([]byte, int, bool) {
	b := w.b
	toolCallInput := w.toolCalls[i]
	out = append(out, '{')
	i++
	removed, first := false, true
	for {
		start := i
		key := skipSpace(b, i)
		if b[key] == '}' {
			// An empty object: nothing but whitespace after its brace.
			return append(out, b[start:key+1]...), key + 1, removed
		}
		keyEnd := stringEnd(b, key)
		colon := skipSpace(b, keyEnd)
		valueStart := skipSpace(b, colon+1)

		mark := len(out)
		if !first {
			out = append(out, ',')
		}
		out = append(out, b[start:valueStart]...)
		var valueEnd int
		var nested bool
		out, valueEnd, nested = w.value(valueStart, out, w.member(h, toolCallInput, b[key:keyEnd]))
		next := skipSpace(b, valueEnd)
		out = append(out, b[valueEnd:next]...)
		if !h.keep && isReservedKey(b[key:keyEnd]) {
			out = out[:mark]
			removed = true
		} else {
			first = false
			removed = removed || nested
		}
		if b[next] == '}' {
			return append(out, '}'), next + 1, removed
		}
		i = next + 1 // past the comma
	}
}

// array is value for the array that starts at b[i], sitting at h. Its items
// are all kept, each without its own reserved members.
func (w *walker) array(i int, out []byte, h held) ([]byte, int, bool) {
	b := w.b
	// An item sits where the array does, but is not held under a member.
	itemHeld := held{keep: h.keep, accounting: h.accounting}
	if h.calls {
		// An item of a tool_calls array is a tool call.
		itemHeld.call = "function"
	}
	out = append(out, '[')
	i++
	item := skipSpace(b, i)
	if b[item] == ']' {
		return append(out, b[i:item+1]...), item + 1, false
	}
	removed := false
	for {
		out = append(out, b[i:item]...)
		var end int
		var nested bool
		out, end, nested = w.value(item, out, itemHeld)
		removed = removed || nested
		next := skipSpace(b, end)
		// The whitespace after the item, then its comma or the closing bracket.
		out = append(out, b[end:next+1]...)
		if b[next] == ']' {
			return out, next + 1, removed
		}
		i = next + 1
		item = skipSpace(b, i)
	}
}

// isReservedKey reports whether raw, a JSON string with its quotes, reads as
// ReservedMetadataKey in any case once its escapes are read.
func isReservedKey(raw []byte) bool {
	if !MentionsReservedKey(raw) {
		return false
	}
	var key string
	return json.Unmarshal(raw, &key) == nil && strings.EqualFold(key, ReservedMetadataKey)
}

// stringEnd returns the index just past the JSON string that starts at b[i].
func stringEnd(b []byte, i int) int {
	for j := i + 1; j < len(b); {
		switch b[j] {
		case '\\':
			j += 2
		case '"':
			return j + 1
		default:
			j++
		}
	}
	return len(b)
}

// skipSpace returns the index of the first byte at or after i that is not
// JSON whitespace.
func skipSpace(b []byte, i int) int {
	for i < len(b) && isSpace(b[i]) {
		i++
	}
	return i
}

func isSpace(c byte) bool {
	return c == ' ' || c == '\t' || c == '\n' || c == '\r'
}

// endsScalar reports whether c ends a number, true, false or null.
func endsScalar(c byte) bool {
	return c == ',' || c == '}' || c == ']' || isSpace(c)
}

// unescapeASCII returns b with each \uXXXX escape of an ASCII character
// replaced by that character. Anything else is kept as written.
func unescapeASCII(b []byte) []byte {
	out := make([]byte, 0, len(b))
	for i := 0; i < len(b); i++ {
		if b[i] == '\\' && i+5 < len(b) && b[i+1] == 'u' {
			if n, err := strconv.ParseUint(string(b[i+2:i+6]), 16, 16); err == nil && n < 0x80 {
				out = append(out, byte(n))
				i += 5
				continue
			}
		}
		out = append(out, b[i])
	}
	return out
}

// containsFold reports whether b contains s, a lower-case ASCII string, with
// its letters in any case.
func containsFold(b []byte, s string) bool {
	pattern := []byte(s)
	for i := 0; i+len(pattern) <= len(b); i++ {
		// A byte that cannot start the pattern is passed over before the
		// slower comparison.
		if b[i]|0x20 != pattern[0]|0x20 {
			continue
		}
		if bytes.EqualFold(b[i:i+len(pattern)], pattern) {
			return true
		}
	}
	return false
}
