package requestview

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"io"
	"regexp"
	"strings"
	"unicode"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// The options of a picture or sound call that a provider reads as text, whatever they
// hold.
var textOptions = map[string]bool{
	"instructions": true, "negative_prompt": true, "hotwords": true, "keywords": true, "keyterms": true, "reference_text": true, "ref_text": true,
}

// optionText is a free text in the options of a request.
type optionText struct {
	kind       textKind
	at         string // names where it is
	text       string
	start, end int // where it is in the option's value, unless it is fixed
}

// textKind is what the checks have to know of a text.
type textKind struct {
	role   string
	sample bool // Field.Sample
	fixed  bool // it cannot be rewritten: a name, or what besideSample says
}

// inOption is what is known of a value in an option.
type inOption struct {
	all    bool // it is read, whatever it holds (textOptions)
	system bool // it is in instructions
	itself bool // it is the value of the option, and not a part of it
}

func optionNamed(name string) inOption {
	return inOption{all: textOptions[strings.ToLower(name)], system: name == "instructions"}
}

// mediaOptionFields is the free texts in the options of a picture or speech request, for
// the checks.
func mediaOptionFields(options models.MediaOptions) []Field {
	var fields []Field
	for _, name := range options.Names() {
		var edits []textEdit
		whole := &Whole{Write: func() { options[name], edits = withTexts(options[name], edits), nil }}
		eachText(name, options[name], func(t optionText) {
			field := t.field()
			if !t.kind.fixed {
				start, end := t.start, t.end // Set keeps no more of t
				field.Whole, field.Set = whole, func(text string) { edits = append(edits, textEdit{start, end, text}) }
			}
			fields = append(fields, field)
		})
	}
	return fields
}

func (t optionText) field() Field {
	return Field{Role: t.kind.role, At: t.at, Text: t.text, Option: true, Sample: t.kind.sample}
}

// OptionTexts is how many texts of options the checks read, how many of them are empty,
// and the bytes in the options of those that can be rewritten. Each that is not empty
// becomes a message.
func OptionTexts(options models.MediaOptions) (all, empty, bytes int64) {
	for name, value := range options {
		eachText(name, value, func(t optionText) {
			all++
			if !t.kind.fixed {
				bytes += int64(t.end - t.start)
			}
			if t.text == "" {
				empty++
			}
		})
	}
	return all, empty, bytes
}

// withOptions gives f a way to go through its texts without making messages of them: main,
// and those in options.
func (f *Fields) withOptions(main *string, options *models.MediaOptions) *Fields {
	f.each = func(read func(role, text string)) {
		read("user", *main)
		for name, value := range *options {
			eachText(name, value, func(t optionText) { read(fieldRole(t.field()), t.text) })
		}
	}
	return f
}

// textEdit puts text in the place of the string at value[start:end].
type textEdit struct {
	start, end int
	text       string
}

// withTexts is value with edits made, which are in order.
func withTexts(value json.RawMessage, edits []textEdit) json.RawMessage {
	size, from := len(value), 0
	for _, e := range edits {
		size += len(e.text)
	}
	out := make([]byte, 0, size)
	for _, e := range edits {
		out = appendJSONString(append(out, value[from:e.start]...), e.text)
		from = e.end
	}
	return append(out, value[from:]...)
}

// formOptionFields is mediaOptionFields for a form.
func formOptionFields(options models.FormOptions) []Field {
	var fields []Field
	for _, name := range options.Names() {
		if isFreeName(name) {
			fields = append(fields, nameText("a name", name).field())
		}
		option, _, _ := strings.Cut(name, "[")
		in := optionNamed(option)
		in.itself = true
		for i, value := range options[name] {
			freeText(name, in, []byte(value), func(t optionText) {
				field := t.field()
				if !t.kind.fixed {
					field.Set = func(text string) { options[name][i] = text }
				}
				fields = append(fields, field)
			})
		}
	}
	return fields
}

// eachText calls read for the free texts in an option, and for the names in it that say
// more than a name does.
func eachText(option string, value json.RawMessage, read func(optionText)) {
	if isFreeName(option) {
		read(nameText("a name", option))
	}
	name := func(in inOption, decoded []byte) inOption {
		name := string(decoded)
		if in.all || isFreeName(name) {
			read(nameText("a name in "+option, name))
		}
		of := optionNamed(name)
		of.all = of.all || in.all
		return of
	}
	in := optionNamed(option)
	in.itself = bytes.HasPrefix(bytes.TrimLeft(value, " \t\r\n"), []byte{'"'})
	models.WalkTexts(value, in, name, func(in inOption, decoded []byte, start, end int) {
		freeText(option, in, decoded, func(t optionText) {
			t.start, t.end = start, end
			read(t)
		})
	})
}

func nameText(at, name string) optionText {
	return optionText{kind: textKind{role: "user", fixed: true}, at: at, text: name}
}

// freeText calls read with the text decoded in an option. A setting, such as "webp" or
// "1024x1024", says nothing, and is none unless all is read.
func freeText(option string, in inOption, decoded []byte, read func(optionText)) {
	if !in.all && len(decoded) <= longestSetting && isSetting(string(decoded)) {
		return
	}
	text := string(decoded)
	if !in.all && isMedia(text) {
		return
	}
	kind := textKind{role: "user", sample: !in.all && isSample(text)}
	if in.system {
		kind.role = "system"
	}
	if kind.sample {
		if beside := besideSample(text); beside != "" {
			read(nameText(option, beside))
		}
	}
	// An identifier of a user, as in the field user, has numbers of persons in it by chance
	// too, each time the same.
	kind.sample = kind.sample || in.itself && option == "safety_identifier"
	read(optionText{kind: kind, at: option, text: text})
}

var words = regexp.MustCompile(`^[A-Za-z]+(?:_[A-Za-z]+)*[0-9]{0,3}$`)

// isFreeName reports whether the name of an option, or of a value in one, is more than a
// setting or words such as silence_duration_ms. In a form it has the names of the values
// too: chunking_strategy[type].
func isFreeName(name string) bool {
	for part := range strings.FieldsFuncSeq(name, func(r rune) bool { return strings.ContainsRune("[].", r) }) {
		if !words.MatchString(part) && !isSetting(part) {
			return true
		}
	}
	return false
}

const longestSetting = 16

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
