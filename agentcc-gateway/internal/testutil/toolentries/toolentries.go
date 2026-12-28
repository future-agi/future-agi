// Package toolentries has tools entries that a caller can write in unusual ways, and what a
// provider can take each of them for. It is for the tests of the rules on tools.
package toolentries

import (
	"encoding/json"
	"fmt"
	"slices"
	"strings"
)

// The names that the entries have.
const (
	Allowed = "get_weather"
	Other   = "delete_all"
	Vendor  = "$web_search"
)

var types = []string{
	`"type":"custom"`, `"type":"builtin_function"`, `"type":"web_search"`, `"type":"function"`,
	`"Type":"custom","type":"builtin_function"`, `"type":"builtin_function","Type":"custom"`,
	`"type":"custom","Type":"builtin_function"`, `"type":"function","Type":"builtin_function"`,
	`"type":"builtin_function","Type":"function"`, `"Type":"function","type":"builtin_function"`,
	`"type":"web_search","Type":"builtin_function"`, `"type":"web_search","Type":"custom"`,
	`"type":"Builtin_Function"`, `"type":"builtin_function "`, `"type":"builtin_function","type":"custom"`,
	`"Type":"custom"`, `"Type":"builtin_function"`, `"Type":"web_search"`, `"type":""`, ``,
}

// parts have a name in one place each, in several spellings.
var parts = []string{
	`"function":{"name":%q,"parameters":{"type":"object"}}`, `"Function":{"name":%q,"parameters":{"type":"object"}}`, `"FUNCTION":{"name":%q}`,
	`"custom":{"name":%q}`, `"Custom":{"name":%q}`, `"name":%q`, `"Name":%q`,
	`"function":{"name":%q,"Name":"get_weather"}`, `"function":{"Name":"get_weather","name":%q}`, `"function":{"Name":%q}`,
	`"custom":{"name":%q,"Name":"get_weather"}`, `"custom":{"Name":%q}`, `"u":%q`,
}

// Entries is every type with one and with two of the parts, in both orders.
func Entries() []string {
	var all []string
	add := func(members ...string) {
		entry := "{" + strings.Join(slices.DeleteFunc(members, func(m string) bool { return m == "" }), ",") + "}"
		if !slices.Contains(all, entry) {
			all = append(all, entry)
		}
	}
	for _, kind := range types {
		for _, first := range parts {
			add(kind, fmt.Sprintf(first, Other))
			add(kind, fmt.Sprintf(first, Allowed))
			for _, second := range parts {
				add(kind, fmt.Sprintf(first, Allowed), fmt.Sprintf(second, Other))
				if strings.Contains(strings.ToLower(first), `"function"`) {
					add(kind, fmt.Sprintf(second, Vendor), fmt.Sprintf(first, Allowed))
					add(kind, fmt.Sprintf(first, Vendor), fmt.Sprintf(second, Allowed))
				}
			}
		}
	}
	return all
}

// Large is an entry with n members beside those that name it.
func Large(n int) string {
	var entry strings.Builder
	entry.WriteString(`{"type":"custom","custom":{"name":"get_weather"}`)
	for i := range n {
		fmt.Fprintf(&entry, `,"m%06d":1`, i)
	}
	return entry.String() + "}"
}

// Tool is what a provider takes an entry for.
type Tool struct{ Type, Name string }

// Readings is what each kind of provider takes the entry for: one that reads its members
// under their exact names or in any letter case, and the first or the last of two.
func Readings(entry []byte) []Tool {
	var all []Tool
	for _, exact := range []bool{true, false} {
		for _, last := range []bool{true, false} {
			if tool, ok := Read(entry, exact, last); ok && !slices.Contains(all, tool) {
				all = append(all, tool)
			}
		}
	}
	return all
}

// Read is the entry for one kind of provider.
func Read(entry []byte, exact, last bool) (tool Tool, ok bool) {
	text := func(raw json.RawMessage) (s string) { _ = json.Unmarshal(raw, &s); return s }
	kind := text(member(entry, "type", exact, last))
	var members map[string]json.RawMessage
	if _ = json.Unmarshal(entry, &members); kind == "" && len(members) == 1 && member(entry, "function", exact, last) == nil {
		for only := range members { // {"google_search":{}}
			return Tool{only, only}, true
		}
	}
	switch kind {
	case "", "function", "builtin_function":
		return Tool{kind, text(member(member(entry, "function", exact, last), "name", exact, last))}, true
	case "custom":
		if custom := member(entry, "custom", exact, last); len(custom) > 0 && custom[0] == '{' {
			return Tool{kind, text(member(custom, "name", exact, last))}, true
		}
		return Tool{kind, text(member(entry, "name", exact, last))}, true
	}
	return Tool{kind, kind}, true
}

func member(object []byte, name string, exact, last bool) (found json.RawMessage) {
	dec := json.NewDecoder(strings.NewReader(string(object)))
	if open, err := dec.Token(); err != nil || open != json.Delim('{') {
		return nil
	}
	for dec.More() {
		key, _ := dec.Token()
		var value json.RawMessage
		if dec.Decode(&value) != nil {
			return nil
		}
		k, _ := key.(string)
		if (k == name || !exact && strings.EqualFold(k, name)) && (last || found == nil) {
			found = value
		}
	}
	return found
}
