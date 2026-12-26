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
		fields = freeName(fields, "a name", name)
		var value any
		dec := json.NewDecoder(bytes.NewReader(options[name]))
		dec.UseNumber()
		if dec.Decode(&value) == nil {
			whole := &Whole{Write: func() { options[name] = marshal(value) }}
			fields = freeTexts(fields, whole, name, name, textOptions[strings.ToLower(name)], value, func(rewritten any) { value = rewritten })
		}
	}
	return fields
}

// formOptionFields is mediaOptionFields for a form.
func formOptionFields(options models.FormOptions) []Field {
	var fields []Field
	for _, name := range options.Names() {
		fields = freeName(fields, "a name", name)
		option, _, _ := strings.Cut(name, "[")
		for i, value := range options[name] {
			fields = freeTexts(fields, nil, name, option, textOptions[strings.ToLower(option)], value, func(rewritten any) { options[name][i] = rewritten.(string) })
		}
	}
	return fields
}

// freeTexts adds the texts in value, the option at at with this name. A setting, such as
// "webp" or "1024x1024", says nothing, and is none of them unless all is read, as it is in
// one of textOptions. set puts another text in the place of value, in whole when that is
// given.
func freeTexts(fields []Field, whole *Whole, at, name string, all bool, value any, set func(any)) []Field {
	switch value := value.(type) {
	case string:
		if !all && (isSetting(value) || isMedia(value)) {
			return fields
		}
		role := "user"
		if name == "instructions" {
			role = "system"
		}
		sample := !all && isSample(value)
		if sample {
			if beside := besideSample(value); beside != "" {
				fields = append(fields, Field{At: at, Text: beside, Option: true})
			}
		}
		// An identifier of a user has numbers of persons in it by chance too, each time the
		// same. The field user, which it takes the place of, is not read at all.
		return append(fields, Field{Role: role, At: at, Text: value, Option: true, Sample: sample || at == "safety_identifier", Set: func(text string) { set(text) }, Whole: whole})
	case []any:
		for i := range value {
			fields = freeTexts(fields, whole, fmt.Sprintf("%s[%d]", at, i), name, all, value[i], func(v any) { value[i] = v })
		}
	case map[string]any:
		for _, key := range slices.Sorted(maps.Keys(value)) {
			if all {
				fields = append(fields, Field{At: "a name in " + at, Text: key, Option: true})
			} else {
				fields = freeName(fields, "a name in "+at, key)
			}
			fields = freeTexts(fields, whole, at+"."+key, key, all || textOptions[strings.ToLower(key)], value[key], func(v any) { value[key] = v })
		}
	}
	return fields
}

var words = regexp.MustCompile(`^[A-Za-z]+(?:_[A-Za-z]+)*[0-9]{0,3}$`)

// freeName adds the name of an option, or of a value in one, when it is more than a
// setting or words such as silence_duration_ms. In a form it has the names of the values
// too: chunking_strategy[type].
func freeName(fields []Field, at, name string) []Field {
	for _, part := range strings.FieldsFunc(name, func(r rune) bool { return strings.ContainsRune("[].", r) }) {
		if !words.MatchString(part) && !isSetting(part) {
			return append(fields, Field{At: at, Text: name, Option: true})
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

// mediaAddress is the beginning of a data address of a sound or a picture, up to its data.
// It can have parameters, such as codecs=vp9,opus, with or without a space before them.
var mediaAddress = regexp.MustCompile(`^data:(?:(?:audio|image|video)/[A-Za-z0-9.+-]{1,32}|application/octet-stream)((?:; {0,2}[A-Za-z0-9-]{1,32}=[A-Za-z0-9.,+"-]{1,64}){0,4})$`)

// mediaData is the data of a data address, and whether the address has parameters.
func mediaData(text string) (data string, parameters, ok bool) {
	head, data, ok := strings.Cut(text, ";base64,")
	if !ok || len(head) > 400 {
		return "", false, false
	}
	address := mediaAddress.FindStringSubmatch(head)
	return data, address != nil && address[1] != "", address != nil
}

// isMedia reports whether text is a sound or a picture as a data address, such as a
// speaker's voice: all of it is base64, and it says nothing else.
func isMedia(text string) bool {
	data, parameters, ok := mediaData(text)
	return ok && !parameters && !strings.ContainsAny(data, "\r\n") && isBase64(data) && !isNumber(data)
}

// besideSample is what a sample (isSample) says that is no sound or picture: the parameters
// of its address, and a last line that is a number. The checks that pass over the sample
// read it. A rule that rewrites it refuses the request, since it has no place of its own.
func besideSample(text string) string {
	data, _, address := mediaData(text)
	if !address {
		data = text
	}
	var beside []string
	if address {
		beside = strings.Split(strings.TrimSuffix(text, ";base64,"+data), ";")[1:]
	}
	data = strings.TrimRight(data, "\r\n")
	if last := data[strings.LastIndexByte(data, '\n')+1:]; isNumber(last) {
		beside = append(beside, last)
	}
	return strings.Join(beside, "\n")
}

// isNumber reports whether text has digits and the signs of a number only.
func isNumber(text string) bool {
	return text != "" && strings.Trim(text, "0123456789+-") == ""
}

// isSample reports whether text is a sound or a picture as base64 alone, or as an address
// with parameters or lines. No words that are written together have capitals, digits and
// signs among them for so long.
func isSample(text string) bool {
	if data, _, ok := mediaData(text); ok {
		return inEqualLines(data) && isBase64(data)
	}
	return len(text) >= 1000 && strings.ContainsAny(text, "+/-_") && strings.ContainsAny(text, "0123456789") &&
		strings.ToLower(text) != text && strings.ToUpper(text) != text && inEqualLines(text) && isBase64(text)
}

// inEqualLines reports whether data is one line, or lines as a program writes base64: all
// but the last have one length, of 60 characters or more. A list that a person wrote has
// none of these.
func inEqualLines(data string) bool {
	lines := strings.Split(strings.ReplaceAll(strings.TrimRight(data, "\r\n"), "\r\n", "\n"), "\n")
	last := len(lines) - 1
	for i, line := range lines {
		if last > 0 && len(lines[0]) < 60 || i < last && len(line) != len(lines[0]) || len(line) > len(lines[0]) {
			return false
		}
	}
	return true
}

// isBase64 reports whether all of data is base64, of either alphabet, also in lines.
func isBase64(data string) bool {
	padding := base64.NoPadding
	if strings.HasSuffix(strings.TrimRight(data, "\r\n"), "=") {
		padding = base64.StdPadding
	}
	encoding := base64.StdEncoding
	if strings.ContainsAny(data, "-_") {
		encoding = base64.URLEncoding
	}
	n, err := io.Copy(io.Discard, base64.NewDecoder(encoding.WithPadding(padding), strings.NewReader(data)))
	return err == nil && n > 0
}
