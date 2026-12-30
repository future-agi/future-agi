package models

import (
	"bytes"
	"encoding/json"
	"reflect"
	"slices"
	"strings"
	"sync"
)

// Unknown-field pass-through, shared by the response types.
//
// A provider answers with more than the OpenAI schema names: Perplexity adds
// citations and search_results, others add their own usage counters. The
// gateway rebuilds every response on its canonical struct, so a field the
// struct does not name is dropped and the caller never learns it existed. The
// request path already keeps unknown fields and forwards them
// (ChatCompletionRequest.Extra); these helpers give the response path the same
// promise.
//
// The set of known keys is read from the struct tags rather than listed by
// hand, so a field added to a struct cannot drift out of its own capture.

var knownFieldsCache sync.Map // reflect.Type -> map[string]bool

// knownJSONFields returns the JSON keys that marshalling t produces.
func knownJSONFields(t reflect.Type) map[string]bool {
	if cached, ok := knownFieldsCache.Load(t); ok {
		return cached.(map[string]bool)
	}
	known := make(map[string]bool, t.NumField())
	for i := range t.NumField() {
		f := t.Field(i)
		if f.PkgPath != "" {
			continue // unexported
		}
		name, _, _ := strings.Cut(f.Tag.Get("json"), ",")
		switch name {
		case "-":
			continue // deliberately not serialized, Extra itself included
		case "":
			name = f.Name // Go's own default when there is no tag
		}
		known[name] = true
	}
	knownFieldsCache.Store(t, known)
	return known
}

// captureExtra records keys t does not name. For optional accounting fields,
// keepEmpty also retains a reported zero or null that omitempty would erase.
// The caller has decoded data into a struct before, so it is valid JSON, an object or
// null. It is walked once and not decoded again.
func captureExtra(data []byte, t reflect.Type, keepEmpty ...string) map[string]json.RawMessage {
	pos := skipJSONWS(data, 0)
	if pos >= len(data) || data[pos] != '{' {
		return nil
	}
	known := knownJSONFields(t)
	var extra map[string]json.RawMessage
	for pos = skipJSONWS(data, pos+1); pos < len(data) && data[pos] != '}'; pos = nextJSONMember(data, pos) {
		keyEnd := skipJSONString(data, pos)
		name := jsonKeyName(data[pos:keyEnd])
		start := jsonMemberValue(data, keyEnd)
		pos = skipJSONValue(data, start)
		v := data[start:pos]
		if known[string(name)] && !(slices.Contains(keepEmpty, string(name)) && (string(v) == "0" || string(v) == "-0" || string(v) == "null")) {
			delete(extra, string(name)) // of a repeated key, the last one counts
			continue
		}
		if extra == nil {
			extra = make(map[string]json.RawMessage)
		}
		extra[string(name)] = bytes.Clone(v)
	}
	if len(extra) == 0 {
		return nil
	}
	return extra
}

// mergeExtra writes the captured keys back beside the ones the struct names.
// A key the struct now names wins: the struct is the gateway's own answer, and
// a stale captured copy of it would undo whatever the gateway normalized.
//
// An upstream can answer 200 and still carry its failure in a field the
// struct does not name (OpenRouter's "error" beside the choices, or "Error",
// "errors", "error_message", "details", "metadata", ... under whatever name
// and case it likes), and that text can echo the URL it was called with,
// credential and all. Extra never holds the model's answer (that lives in the
// fields the struct names, choices above all), so every captured value, under
// every key, passes through with its URL credentials removed: each JSON
// string in it is redacted as the text it decodes to (RedactCredentials), and
// so is the key itself. A value or key holding no credential is written byte
// for byte as it came.
func mergeExtra(data []byte, extra map[string]json.RawMessage) ([]byte, error) {
	if len(extra) == 0 {
		return data, nil
	}
	var obj map[string]json.RawMessage
	if err := json.Unmarshal(data, &obj); err != nil {
		return nil, err
	}
	for k, v := range extra {
		if _, taken := obj[k]; taken {
			continue
		}
		if rk := RedactCredentials(k); rk != k {
			k = rk
			if _, taken := obj[k]; taken {
				continue
			}
		}
		obj[k] = redactExtraValue(v)
	}
	return json.Marshal(obj)
}

// redactExtraValue is the raw JSON value v with the URL credentials removed
// from each string in it (RedactCredentials on the text the string decodes
// to). Only a string holding a credential changes; every other byte of v,
// and v itself when it has none, is kept.
func redactExtraValue(v json.RawMessage) json.RawMessage {
	var out []byte
	text := 0 // start of the bytes not yet copied to out
	for i := 0; i < len(v); {
		if v[i] != '"' {
			i++
			continue
		}
		end := i + 1
		for end < len(v) && v[end] != '"' {
			if v[end] == '\\' {
				end++
			}
			end++
		}
		if end >= len(v) {
			break // unterminated: not valid JSON, leave the rest as it is
		}
		end++
		if redacted, ok := redactExtraString(v[i:end]); ok {
			out = append(out, v[text:i]...)
			out = append(out, redacted...)
			text = end
		}
		i = end
	}
	if out == nil {
		return v
	}
	return append(out, v[text:]...)
}

// redactExtraString is the JSON string literal with its URL credentials
// removed, and whether it changed.
func redactExtraString(literal []byte) ([]byte, bool) {
	if !bytes.ContainsAny(literal, `:\`) {
		return nil, false
	}
	var s string
	if err := json.Unmarshal(literal, &s); err != nil {
		return nil, false
	}
	redacted := RedactCredentials(s)
	if redacted == s {
		return nil, false
	}
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(redacted); err != nil {
		return nil, false
	}
	return bytes.TrimSuffix(buf.Bytes(), []byte("\n")), true
}
