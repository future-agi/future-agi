package models

import (
	"encoding/json"
	"slices"
	"strings"
)

// A tools entry that is no plain function goes to the provider with the caller's bytes
// (Tool.Raw). Most providers read its members under their exact names, some in any letter
// case. A rule on tools asks what each of them would read.

// toolMembers are the members that say which tool an entry is.
var toolMembers = []string{"type", "function", "custom", "name"}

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

// Readings are the tools that a provider can read in the entry: the one that t says, and
// another one when some member that names the tool is written in other letters, such as
// "Type". A plain function has one, since the provider gets it as the gateway writes it.
func (t Tool) Readings() []Tool {
	folded, other := foldMembers(t.Raw, true)
	if !other {
		return []Tool{t}
	}
	loose := readTool(folded)
	loose.AllowedCallers = t.AllowedCallers
	return []Tool{t, loose}
}

// foldMembers writes the members that name a tool in their exact letters, also those
// within function and custom. other is false when they are so already.
func foldMembers(raw json.RawMessage, entry bool) (folded json.RawMessage, other bool) {
	members, err := objectMembers(raw)
	if err != nil {
		return raw, false
	}
	object := make(map[string]json.RawMessage, len(members))
	for _, m := range members {
		name, value := m.key, m.value
		for _, known := range toolMembers {
			if strings.EqualFold(name, known) && (entry || known == "name") {
				other = other || name != known
				name = known
			}
		}
		if entry && (name == "function" || name == "custom") {
			inner, changed := foldMembers(value, false)
			value, other = inner, other || changed
		}
		object[name] = value
	}
	folded, _ = json.Marshal(object)
	return folded, other
}

// RepeatsAMember reports an entry that writes one member twice, in the same or in another
// letter case, also within function or custom. Which of the two counts is for the provider
// to say.
func (t Tool) RepeatsAMember() bool {
	entry, _ := objectMembers(t.Raw)
	return repeats(entry) || slices.ContainsFunc(entry, func(m jsonMember) bool {
		inner, _ := objectMembers(m.value)
		return (strings.EqualFold(m.key, "function") || strings.EqualFold(m.key, "custom")) && repeats(inner)
	})
}

func repeats(members []jsonMember) bool {
	for i, m := range members {
		if slices.ContainsFunc(members[:i], func(before jsonMember) bool { return strings.EqualFold(before.key, m.key) }) {
			return true
		}
	}
	return false
}
