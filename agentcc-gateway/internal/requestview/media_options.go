package requestview

import (
	"bytes"
	"encoding/json"
	"fmt"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// mediaOptionFields is every text in the options of a picture or speech request: a
// provider reads some of them (instructions), so the checks do too.
func mediaOptionFields(options models.MediaOptions) []Field {
	var fields []Field
	for _, name := range options.Names() {
		var value any
		dec := json.NewDecoder(bytes.NewReader(options[name]))
		dec.UseNumber()
		if dec.Decode(&value) == nil {
			fields = appendTexts(fields, name, value, func(rewritten any) { options[name] = marshal(rewritten) })
		}
	}
	return fields
}

// formOptionFields is mediaOptionFields for a form.
func formOptionFields(options models.FormOptions) []Field {
	var fields []Field
	for _, name := range options.Names() {
		for i, value := range options[name] {
			fields = appendTexts(fields, name, value, func(rewritten any) { options[name][i] = rewritten.(string) })
		}
	}
	return fields
}

func appendTexts(fields []Field, at string, value any, set func(any)) []Field {
	switch value := value.(type) {
	case string:
		if strings.HasPrefix(value, "data:") && strings.Contains(value, ";base64,") {
			return fields // a sound, such as a speaker's voice
		}
		role := "user"
		if at == "instructions" {
			role = "system"
		}
		return append(fields, Field{Role: role, At: at, Text: value, Set: func(text string) { set(text) }})
	case []any:
		for i := range value {
			fields = appendTexts(fields, fmt.Sprintf("%s[%d]", at, i), value[i], func(v any) { value[i] = v; set(value) })
		}
	case map[string]any:
		names := make([]string, 0, len(value))
		for name := range value {
			names = append(names, name)
		}
		slices.Sort(names)
		for _, name := range names {
			fields = appendTexts(fields, at+"."+name, value[name], func(v any) { value[name] = v; set(value) })
		}
	}
	return fields
}
