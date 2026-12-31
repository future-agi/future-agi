package piiscrub

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"regexp"
	"strconv"
	"strings"
	"unicode"

	"go.opentelemetry.io/collector/pdata/pcommon"
)

// HiddenIO replaces a content value of a project whose redaction mode is
// hide_io. The backend's shared trace view writes the same text (_HIDDEN_IO in
// futureagi/tracer/utils/shared_trace_projection.py).
const HiddenIO = "[hidden: io]"

// HideIO selects the hide_io redaction mode for the project that c belongs to.
// Later walks with c replace the project's inputs, outputs, messages, tool
// payloads, metadata, request parameters, status messages and event text with
// HiddenIO. Every other value is scanned as in the default mode.
func (c *Cache) HideIO() { c.hideIO = true }

// hideMaxStructuralBytes bounds the text kept under a structural name such as
// a message role or a tool call id. Longer text there is treated as content.
const hideMaxStructuralBytes = 256

type hideClass uint8

const (
	hideNone     hideClass = iota // not content; content nested in it is hidden
	hideNever                     // read by conversion or covered by another rule
	hideContent                   // hidden, except structural names and counts
	hideMetadata                  // hidden, except ids and numbers
	hideAlways                    // hidden whatever its suffix or type
)

type hideKind uint8

const (
	hideNumber hideKind = iota // an integer, a double or a bool
	hideText
	hideTree // a map or a list
)

// Adapter copies of a traced entity's input and output, matched like
// keyAdapterContentPrefixes.
var hideInputOutputPrefixes = []string{
	"traceloop.entity.input",
	"traceloop.entity.output",
	"langfuse.observation.input",
	"langfuse.observation.output",
	"langfuse.trace.input",
	"langfuse.trace.output",
}

// Span metadata and request parameters, which the backend's shared trace view
// treats as content. End-user metadata (user.metadata) describes the user, not
// the span, and is scanned instead. Compared with the lower-cased key.
var hideMetadataExact = map[string]struct{}{
	"metadata":                              {},
	"gen_ai.request.parameters":             {},
	"llm.invocation_parameters":             {},
	"langfuse.observation.model.parameters": {},
}

var hideMetadataPrefixes = []string{
	"metadata.",
	"traceloop.association.properties",
	"langfuse.observation.metadata",
	"langfuse.trace.metadata",
}

// hideStructuralSuffixes extend keyStructuralSuffixes with the names of ids,
// versions, timings and formats. Compared with the lower-cased key after '-'
// is written as '_'.
var hideStructuralSuffixes = []string{
	".id", "_id", ".ids", "_ids", ".key", ".version", "_version", ".label", "_label",
	"_type", "_kind", "_role", "_name", "_model", "_status", "_reason", "_reasons",
	"_tokens", ".count", "_count", ".time", "_time", ".timestamp", "_timestamp", "_ms",
	".length", "_length", ".size", "_size", ".index", "_index", ".format", "_format",
	"_encoding", "_tier",
}

// hideAnyWord marks a key as content wherever the word appears in it.
var hideAnyWord = hideWordSet(
	"input", "inputs", "output", "outputs", "message", "messages", "prompt", "prompts",
	"completion", "completions", "content", "contents", "text", "body",
	"transcript", "transcripts", "transcription", "utterance", "utterances",
	"question", "questions", "answer", "answers", "argument", "arguments", "args", "kwargs",
	"instruction", "instructions", "document", "documents", "thought", "thoughts",
	"attachment", "attachments", "recording", "recordings",
)

// hideLastWord marks a key as content only as its last word, as each also
// starts structural names (gen_ai.response.model, db.query.duration).
var hideLastWord = hideWordSet(
	"query", "response", "responses", "result", "results", "reasoning", "thinking",
	"summary", "explanation", "history", "conversation", "statement", "tools", "functions",
)

// hideToolWord marks a key as content next to the word tool or function.
var hideToolWord = hideWordSet(
	"call", "calls", "parameters", "schema", "definition", "definitions", "description",
	"query", "response", "responses", "result", "results",
)

// hideMeteredWord marks counts and charges, which conversion reads.
var hideMeteredWord = hideWordSet(
	"token", "tokens", "usage", "cost", "costs", "count", "price",
)

// hideNumberWord names the content keys whose numbers and bools are content.
// Numbers under other content keys are counts, positions or timings.
var hideNumberWord = hideWordSet(
	"value", "content", "text", "body", "input", "output", "result", "response",
	"arguments", "answer", "prompt", "completion", "query",
)

func hideWordSet(words ...string) map[string]struct{} {
	set := make(map[string]struct{}, len(words))
	for _, word := range words {
		set[word] = struct{}{}
	}
	return set
}

// hideWords splits a key into lower-cased words at punctuation and at a change
// from lower to upper case. List positions are left out.
func hideWords(key string) []string {
	var words []string
	var word []rune
	flush := func() {
		if len(word) != 0 && !unicode.IsDigit(word[0]) {
			words = append(words, string(word))
		}
		word = word[:0]
	}
	var prev rune
	for _, r := range key {
		if !unicode.IsLetter(r) && !unicode.IsDigit(r) {
			flush()
			prev = 0
			continue
		}
		if unicode.IsUpper(r) && unicode.IsLower(prev) {
			flush()
		}
		word = append(word, unicode.ToLower(r))
		prev = r
	}
	flush()
	return words
}

func hideHasWord(words []string, set map[string]struct{}) bool {
	for _, word := range words {
		if _, ok := set[word]; ok {
			return true
		}
	}
	return false
}

func hideHasLastWord(words []string, set map[string]struct{}) bool {
	if len(words) == 0 {
		return false
	}
	_, ok := set[words[len(words)-1]]
	return ok
}

func hideHasPrefix(key string, prefixes []string) bool {
	for _, prefix := range prefixes {
		if strings.HasPrefix(key, prefix) {
			return true
		}
	}
	return false
}

func hideHasSuffix(key string, suffixes []string) bool {
	for _, suffix := range suffixes {
		if strings.HasSuffix(key, suffix) {
			return true
		}
	}
	return false
}

// hideClassOf classifies an attribute name, or the dotted path of a nested
// one. The rules of IsContentKey apply first, except that it also selects
// token counts, which hidesValue keeps.
func hideClassOf(key string, words []string) hideClass {
	if hideHasPrefix(key, hideInputOutputPrefixes) {
		return hideAlways
	}
	lower := keyLower(key)
	if lower == "user.metadata" || strings.HasPrefix(lower, flatMetadataPrefix) ||
		strings.HasPrefix(lower, "fi.attachment.") || keyIsCallNumber(key) {
		return hideNever
	}
	if _, ok := hideMetadataExact[lower]; ok || hideHasPrefix(lower, hideMetadataPrefixes) {
		return hideMetadata
	}
	// The model, provider, operation name and tags columns.
	if IsWholeValueKey(key) {
		return hideNever
	}
	if _, ok := keyContentExact[lower]; ok {
		return hideContent
	}
	if _, ok := keyConverterInputOutput[lower]; ok {
		return hideContent
	}
	for _, sub := range keyContentSubstrings {
		if strings.Contains(lower, sub) {
			return hideContent
		}
	}
	if hideHasWord(words, hideAnyWord) || hideHasLastWord(words, hideLastWord) {
		return hideContent
	}
	if hideHasWord(words, hideToolOwner) && hideHasWord(words, hideToolWord) {
		return hideContent
	}
	return hideNone
}

var hideToolOwner = hideWordSet("tool", "tools", "function", "functions")

// hidesValue decides one value. hide replaces it whole; search asks the caller
// to look for content nested in it. Every event attribute is content unless
// its name is structural, as in the default mode every event attribute is
// scanned.
func hidesValue(key string, event bool, kind hideKind, text string) (hide, search bool) {
	words := hideWords(key)
	class := hideClassOf(key, words)
	switch class {
	case hideNever:
		return false, false
	case hideAlways:
		return true, false
	case hideNone:
		if !event {
			return false, true
		}
	}
	metered := hideHasWord(words, hideMeteredWord)
	switch kind {
	case hideNumber:
		return class == hideContent && !metered && hideHasLastWord(words, hideNumberWord), false
	case hideText:
		if len(text) > hideMaxStructuralBytes {
			return true, false
		}
		body := strings.TrimSpace(text)
		if strings.HasPrefix(body, "{") || strings.HasPrefix(body, "[") {
			return true, false
		}
		lower := strings.ReplaceAll(keyLower(key), "-", "_")
		if class == hideMetadata {
			return !strings.HasSuffix(lower, "_id") && !strings.HasSuffix(lower, ".id"), false
		}
		if hideHasSuffix(lower, keyStructuralSuffixes) || hideHasSuffix(lower, hideStructuralSuffixes) {
			return false, false
		}
		if metered {
			// Some senders write counts and charges as text.
			if _, err := strconv.ParseFloat(body, 64); err == nil {
				return false, false
			}
		}
	}
	return true, false
}

// hideMaxPathBytes bounds the path a nested name is judged under. Past it the
// name is judged alone.
const hideMaxPathBytes = 512

func hidePath(parent, name string) string {
	if parent == "" || len(parent) > hideMaxPathBytes {
		return name
	}
	return parent + "." + name
}

// hideValue applies the hide_io mode to the value of one attribute, in place.
// It reports whether the value was replaced as a whole, so that nothing of it
// is left to scan. Empty values stay empty.
func hideValue(key string, v pcommon.Value, event bool, depth int) bool {
	kind, text := hideTree, ""
	switch v.Type() {
	case pcommon.ValueTypeEmpty:
		return false
	case pcommon.ValueTypeInt, pcommon.ValueTypeDouble, pcommon.ValueTypeBool:
		kind = hideNumber
	case pcommon.ValueTypeStr:
		kind, text = hideText, v.Str()
	case pcommon.ValueTypeBytes:
		kind, text = hideText, string(v.Bytes().AsRaw())
	}
	if kind == hideText && text == "" {
		return false
	}
	hide, search := hidesValue(key, event, kind, text)
	if hide {
		v.SetStr(HiddenIO)
		return true
	}
	return search && hideNested(key, v, depth)
}

// hideNested hides the content nested in a value whose own name is not
// content: in maps, in lists and in text that holds JSON.
func hideNested(key string, v pcommon.Value, depth int) bool {
	switch v.Type() {
	case pcommon.ValueTypeStr, pcommon.ValueTypeBytes:
		text := ""
		if v.Type() == pcommon.ValueTypeStr {
			text = v.Str()
		} else {
			text = string(v.Bytes().AsRaw())
		}
		out, changed := hideJSONText(key, text, depth, 0)
		if changed {
			v.SetStr(out)
		}
		return changed && out == HiddenIO
	case pcommon.ValueTypeMap:
		if depth >= valueMaxDepth {
			v.SetStr(HiddenIO)
			return true
		}
		v.Map().Range(func(name string, child pcommon.Value) bool {
			hideValue(hidePath(key, name), child, false, depth+1)
			return true
		})
	case pcommon.ValueTypeSlice:
		if depth >= valueMaxDepth {
			v.SetStr(HiddenIO)
			return true
		}
		items := v.Slice()
		for i := 0; i < items.Len(); i++ {
			hideNested(key, items.At(i), depth+1)
		}
	}
	return false
}

// hideJSONText hides the content nested in text that holds a JSON object or
// list, through up to valueMaxJSONLayers encodings. Text without content is
// returned as it came. Text that opens like JSON but cannot be decoded, such
// as a truncated document, is hidden whole when it names a content key.
func hideJSONText(key, text string, depth, layers int) (string, bool) {
	body := strings.TrimSpace(text)
	if !valueOpensJSON(body) {
		return text, false
	}
	if layers >= valueMaxJSONLayers {
		return HiddenIO, true
	}
	decoder := json.NewDecoder(strings.NewReader(body))
	decoder.UseNumber()
	var document any
	err := decoder.Decode(&document)
	if err == nil {
		if _, trailing := decoder.Token(); !errors.Is(trailing, io.EOF) {
			err = errors.New("piiscrub: more than one JSON document")
		}
	}
	if err != nil {
		if hideNamesContent(key, body) {
			return HiddenIO, true
		}
		return text, false
	}
	hidden, changed := hideRaw(key, document, depth, layers+1)
	if !changed {
		return text, false
	}
	if s, ok := hidden.(string); ok && s == HiddenIO {
		return HiddenIO, true
	}
	var buf bytes.Buffer
	encoder := json.NewEncoder(&buf)
	encoder.SetEscapeHTML(false)
	if err := encoder.Encode(hidden); err != nil {
		return HiddenIO, true
	}
	return strings.TrimSuffix(buf.String(), "\n"), true
}

// hideRaw is hideNested for a decoded JSON value.
func hideRaw(key string, value any, depth, layers int) (any, bool) {
	changed := false
	switch v := value.(type) {
	case string:
		return hideJSONText(key, v, depth, layers)
	case map[string]any:
		if depth >= valueMaxDepth {
			return HiddenIO, true
		}
		for name, child := range v {
			if out, hidden := hideRawChild(hidePath(key, name), child, depth+1, layers); hidden {
				v[name], changed = out, true
			}
		}
	case []any:
		if depth >= valueMaxDepth {
			return HiddenIO, true
		}
		for i, item := range v {
			if out, hidden := hideRaw(key, item, depth+1, layers); hidden {
				v[i], changed = out, true
			}
		}
	}
	return value, changed
}

func hideRawChild(key string, value any, depth, layers int) (any, bool) {
	kind, text := hideNumber, ""
	switch v := value.(type) {
	case nil:
		return nil, false
	case string:
		if v == "" {
			return v, false
		}
		kind, text = hideText, v
	case map[string]any, []any:
		kind = hideTree
	}
	hide, search := hidesValue(key, false, kind, text)
	if hide {
		return HiddenIO, true
	}
	if !search {
		return value, false
	}
	return hideRaw(key, value, depth, layers)
}

// hideQuotedName finds the object keys of text that is not valid JSON,
// including escaped and single-quoted ones.
var hideQuotedName = regexp.MustCompile(`["']([^"'\\]{1,128})\\*["']\s*:`)

func hideNamesContent(key, body string) bool {
	for _, match := range hideQuotedName.FindAllStringSubmatch(body, -1) {
		if hide, _ := hidesValue(hidePath(key, match[1]), false, hideTree, ""); hide {
			return true
		}
	}
	return false
}
