package models

import (
	"encoding/json"
	"strings"
	"unicode"
)

// A tools entry that is no plain function goes to the provider with the caller's bytes
// (Tool.Raw). Most providers read its members under their exact names, some in any letter
// case. A rule on tools asks what each of them would read.

// MaxToolMembers is how many members such an entry, its function or its custom part can
// have where a rule on tools holds. The largest that a provider documents has about twenty.
const MaxToolMembers = 200

// toolMembers are the members that say which tool an entry is, by their folded names, and
// describedMembers those that say it within function and custom.
var (
	toolMembers      = map[string]string{foldName("type"): "type", foldName("function"): "function", foldName("custom"): "custom", foldName("name"): "name"}
	describedMembers = map[string]string{foldName("name"): "name", foldName("description"): "description"}
)

// Readings are the tools that a provider can read in the entry: one, or two when a member
// that names the tool is written in other letters, such as "Type": under the exact names
// first, then in any letters. A plain function has one, since the provider gets it as the
// gateway writes it. clear is false when nobody can say which tool it is: some member stands
// there twice, in the same or in other letters, or there are more than MaxToolMembers.
func (t Tool) Readings() (readings []Tool, clear bool) {
	if len(t.Raw) == 0 {
		return []Tool{t}, true
	}
	folded, other, clear := foldMembers(t.Raw, toolMembers, describedMembers)
	if !other {
		return []Tool{t}, clear
	}
	exact, loose := readTool(t.Raw), readTool(folded)
	exact.AllowedCallers, loose.AllowedCallers = t.AllowedCallers, t.AllowedCallers
	return []Tool{exact, loose}, clear
}

// readTool is the entry raw under the exact names of its members, the last one of a name
// that repeats.
func readTool(raw json.RawMessage) Tool {
	var entry, function map[string]json.RawMessage
	_ = json.Unmarshal(raw, &entry)
	_ = json.Unmarshal(entry["function"], &function)
	t := Tool{Raw: raw}
	_ = json.Unmarshal(entry["type"], &t.Type)
	_ = json.Unmarshal(function["name"], &t.Function.Name)
	_ = json.Unmarshal(function["description"], &t.Function.Description)
	_ = json.Unmarshal(function["strict"], &t.Function.Strict)
	t.Function.Parameters = function["parameters"]
	return t
}

// foldMembers writes the members of known in their exact letters, and those of within in the
// function and the custom part. other is false when they are so already, and folded is raw
// then. It looks at each member once, and at none of an object with too many.
func foldMembers(raw json.RawMessage, known map[string]string, within ...map[string]string) (folded json.RawMessage, other, clear bool) {
	members, more, err := firstMembers(raw, MaxToolMembers)
	if err != nil || more {
		return raw, false, !more
	}
	clear = true
	object, seen := make(map[string]json.RawMessage, len(members)), make(map[string]bool, len(members))
	for _, m := range members {
		fold, name, value := foldName(m.key), m.key, m.value
		clear = clear && !seen[fold]
		seen[fold] = true
		if exact, ok := known[fold]; ok {
			other = other || name != exact
			name = exact
		}
		if len(within) > 0 && (name == "function" || name == "custom") {
			inner, otherWithin, clearWithin := foldMembers(value, within[0])
			value, other, clear = inner, other || otherWithin, clear && clearWithin
		}
		object[name] = value
	}
	if !other {
		return raw, false, clear
	}
	folded, _ = json.Marshal(object)
	return folded, true, clear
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
