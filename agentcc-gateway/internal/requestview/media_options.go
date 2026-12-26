package requestview

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"maps"
	"regexp"
	"slices"
	"strings"
	"unicode"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// The options of a picture or sound call that a provider reads as text, whatever they
// hold.
var textOptions = map[string]bool{
	"instructions": true, "negative_prompt": true, "hotwords": true, "keywords": true, "keyterms": true, "reference_text": true, "ref_text": true,
}

// mediaOptionFields is the free texts in the options of a picture or speech request
// (freeTexts), for the checks.
func mediaOptionFields(options models.MediaOptions) []Field {
	var fields []Field
	for _, name := range options.Names() {
		var value any
		dec := json.NewDecoder(bytes.NewReader(options[name]))
		dec.UseNumber()
		if dec.Decode(&value) == nil {
			whole := &Whole{Write: func() { options[name] = marshal(value) }}
			fields = freeTexts(fields, whole, name, name, value, func(rewritten any) { value = rewritten })
		}
	}
	return fields
}

// formOptionFields is mediaOptionFields for a form.
func formOptionFields(options models.FormOptions) []Field {
	var fields []Field
	for _, name := range options.Names() {
		for i, value := range options[name] {
			fields = freeTexts(fields, nil, name, strings.TrimSuffix(name, "[]"), value, func(rewritten any) { options[name][i] = rewritten.(string) })
		}
	}
	return fields
}

// freeTexts adds the texts in value, the option at at with this name. A setting, such as
// "webp" or "1024x1024", says nothing, and is none of them. set puts another text in the
// place of value, in whole when that is given.
func freeTexts(fields []Field, whole *Whole, at, name string, value any, set func(any)) []Field {
	switch value := value.(type) {
	case string:
		if !textOptions[name] && (isSetting(value) || isMedia(value)) {
			return fields
		}
		role := "user"
		if name == "instructions" {
			role = "system"
		}
		return append(fields, Field{Role: role, At: at, Text: value, Option: true, Set: func(text string) { set(text) }, Whole: whole})
	case []any:
		for i := range value {
			fields = freeTexts(fields, whole, fmt.Sprintf("%s[%d]", at, i), name, value[i], func(v any) { value[i] = v })
		}
	case map[string]any:
		for _, key := range slices.Sorted(maps.Keys(value)) {
			if !models.OptionName(key) {
				fields = append(fields, Field{At: "a name in " + at, Text: key, Option: true})
			}
			fields = freeTexts(fields, whole, at+"."+key, key, value[key], func(v any) { value[key] = v })
		}
	}
	return fields
}

var setting = regexp.MustCompile(`^[A-Za-z0-9_.:/+-]{0,16}$`)

// isSetting reports whether text is one short word, as the value of a setting is, and
// not a number that can name a person.
func isSetting(text string) bool {
	digits := 0
	for _, r := range text {
		if unicode.IsDigit(r) {
			digits++
		}
	}
	return digits <= 8 && setting.MatchString(text)
}

var mediaAddress = regexp.MustCompile(`^data:(?:audio|image)/[A-Za-z0-9.+-]{1,32};base64$`)

// isMedia reports whether text is a sound or a picture as a data address, such as a
// speaker's voice: all of it is base64.
func isMedia(text string) bool {
	head, data, _ := strings.Cut(text, ",")
	if data == "" || !mediaAddress.MatchString(head) || strings.ContainsAny(data, "\r\n") {
		return false
	}
	encoding := base64.StdEncoding
	if !strings.HasSuffix(data, "=") {
		encoding = base64.RawStdEncoding
	}
	_, err := io.Copy(io.Discard, base64.NewDecoder(encoding, strings.NewReader(data)))
	return err == nil
}
