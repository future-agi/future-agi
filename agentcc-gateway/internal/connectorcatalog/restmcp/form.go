package restmcp

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"sort"
	"strings"
)

// A tool whose inputSchema root carries x-bodyEncoding: form sends its body
// input as application/x-www-form-urlencoded (the generator's README,
// "Request contract"). The body input is an object of declared fields; each
// goes out under its x-wireName (else its name), a list as one key per
// element, and a boolean as the words its x-formValues give (else true or
// false; a boolean with no word for false leaves the field out). Only
// declared fields are sent, and no refusal names a value the caller gave.

const (
	keyBodyEncoding = "x-bodyEncoding"
	keyFormValues   = "x-formValues"
	encodingForm    = "form"
	contentTypeForm = "application/x-www-form-urlencoded"
	contentTypeJSON = "application/json"
)

// formField is one field of a form body.
type formField struct {
	name, wire string
	types      []string // the field's "type": one scalar, or "array"
	itemTypes  []string // an array's items' "type"
	trueText   string   // what true goes out as
	falseText  string   // what false goes out as; "" leaves the field out
}

func (f *formField) list() bool { return contains(f.types, "array") }

// formBody is the body input of a form tool.
type formBody struct {
	fields   map[string]*formField
	names    []string // the declared field names, sorted
	required []string
}

var scalarTypes = []string{"string", "integer", "number", "boolean"}

// parseFormBody reads the body input's schema. For a tool that does not send
// a form, it only refuses the form annotations on the body's fields: a JSON
// body is sent as written, so a wire name there would be ignored.
func parseFormBody(prop map[string]json.RawMessage, isForm bool) (*formBody, error) {
	var props map[string]map[string]json.RawMessage
	if v, ok := prop["properties"]; ok {
		if err := json.Unmarshal(v, &props); err != nil {
			return nil, errors.New("properties is not an object of schemas")
		}
	}
	if !isForm {
		for name, field := range props {
			for _, k := range []string{keyWireName, keyFormValues} {
				if _, ok := field[k]; ok {
					return nil, fmt.Errorf("field %q carries %s, which only a form body's field may (the root has no %s)",
						name, k, keyBodyEncoding)
				}
			}
		}
		return nil, nil
	}
	if t := schemaTypes(prop["type"]); len(t) != 1 || t[0] != "object" || len(props) == 0 {
		return nil, errors.New("a form body must be an object with declared fields")
	}
	fb := &formBody{fields: map[string]*formField{}}
	wires := map[string]string{}
	for name, field := range props {
		f := &formField{name: name, wire: name, types: schemaTypes(field["type"]), trueText: "true", falseText: "false"}
		if v, ok := field[keyWireName]; ok {
			if err := json.Unmarshal(v, &f.wire); err != nil || f.wire == "" {
				return nil, fmt.Errorf("field %q: %s is not a name", name, keyWireName)
			}
		}
		if other, dup := wires[f.wire]; dup {
			return nil, fmt.Errorf("fields %q and %q go out under one name", other, name)
		}
		wires[f.wire] = name
		switch {
		case len(f.types) == 1 && contains(scalarTypes, f.types[0]):
		case len(f.types) == 1 && f.types[0] == "array":
			var items map[string]json.RawMessage
			if json.Unmarshal(field["items"], &items) != nil {
				return nil, fmt.Errorf("field %q is a list with no items schema", name)
			}
			f.itemTypes = schemaTypes(items["type"])
			if len(f.itemTypes) != 1 || !contains(scalarTypes, f.itemTypes[0]) {
				return nil, fmt.Errorf("field %q is a list of something other than text, numbers or booleans", name)
			}
		default:
			return nil, fmt.Errorf("field %q is not one of %s or a list of them; a form carries text", name, strings.Join(scalarTypes, ", "))
		}
		if v, ok := field[keyFormValues]; ok {
			if len(f.types) != 1 || f.types[0] != "boolean" {
				return nil, fmt.Errorf("field %q: %s belongs on a boolean", name, keyFormValues)
			}
			var words map[string]string
			if err := json.Unmarshal(v, &words); err != nil || words["true"] == "" {
				return nil, fmt.Errorf("field %q: %s must give the word for true", name, keyFormValues)
			}
			for k := range words {
				if k != "true" && k != "false" {
					return nil, fmt.Errorf("field %q: %s names only true and false", name, keyFormValues)
				}
			}
			f.trueText, f.falseText = words["true"], words["false"]
		}
		fb.fields[name] = f
		fb.names = append(fb.names, name)
	}
	sort.Strings(fb.names)
	if v, ok := prop["required"]; ok {
		if err := json.Unmarshal(v, &fb.required); err != nil {
			return nil, errors.New("required is not a list of names")
		}
		for _, r := range fb.required {
			if fb.fields[r] == nil {
				return nil, fmt.Errorf("requires %q, which it does not define", r)
			}
		}
	}
	return fb, nil
}

// encode encodes the body argument as a form. Every refusal names the
// argument and, at most, a field the tool declares: never a value, and never
// a field name the caller made up.
func (fb *formBody) encode(v json.RawMessage) ([]byte, error) {
	dec := json.NewDecoder(bytes.NewReader(v))
	dec.UseNumber()
	if tok, err := dec.Token(); err != nil || tok != json.Delim('{') {
		return nil, argErrorf("argument %q must be an object of the fields %s", bodyInput, strings.Join(fb.names, ", "))
	}
	form := url.Values{}
	seen, present := map[string]bool{}, map[string]bool{}
	for dec.More() {
		keyTok, err := dec.Token()
		if err != nil {
			return nil, argErrorf("argument %q is not valid JSON", bodyInput)
		}
		key, _ := keyTok.(string)
		f := fb.fields[key]
		if f == nil {
			return nil, argErrorf("argument %q has a field the tool does not define; it takes %s", bodyInput, strings.Join(fb.names, ", "))
		}
		if seen[key] {
			return nil, argErrorf("argument %q gives the field %q twice", bodyInput, key)
		}
		seen[key] = true
		var raw json.RawMessage
		if err := dec.Decode(&raw); err != nil {
			return nil, argErrorf("argument %q is not valid JSON", bodyInput)
		}
		if isNull(raw) {
			continue
		}
		present[key] = true
		values, err := f.texts(raw)
		if err != nil {
			return nil, err
		}
		form[f.wire] = append(form[f.wire], values...)
	}
	if _, err := dec.Token(); err != nil {
		return nil, argErrorf("argument %q is not valid JSON", bodyInput)
	}
	for _, r := range fb.required {
		if !present[r] {
			return nil, argErrorf("missing required field %q of argument %q", r, bodyInput)
		}
	}
	return []byte(form.Encode()), nil
}

// texts is one field's value as the form's texts for it.
func (f *formField) texts(raw json.RawMessage) ([]string, error) {
	if !f.list() {
		text, ok, err := f.scalar(raw, f.types[0])
		if err != nil {
			return nil, err
		}
		if !ok {
			return nil, nil
		}
		return []string{text}, nil
	}
	var items []json.RawMessage
	if t := bytes.TrimSpace(raw); len(t) == 0 || t[0] != '[' || json.Unmarshal(t, &items) != nil {
		return nil, argErrorf("field %q of argument %q must be a list", f.name, bodyInput)
	}
	out := make([]string, 0, len(items))
	for _, it := range items {
		if isNull(it) {
			return nil, argErrorf("field %q of argument %q must not hold null", f.name, bodyInput)
		}
		text, _, err := (&formField{name: f.name, trueText: "true", falseText: "false"}).scalar(it, f.itemTypes[0])
		if err != nil {
			return nil, err
		}
		out = append(out, text)
	}
	return out, nil
}

// scalar is one JSON value of type want as text; ok is false for a false
// that has no word and is left out.
func (f *formField) scalar(raw json.RawMessage, want string) (text string, ok bool, err error) {
	wrong := argErrorf("field %q of argument %q must be %s", f.name, bodyInput, article(want))
	v := bytes.TrimSpace(raw)
	if len(v) == 0 {
		return "", false, wrong
	}
	switch want {
	case "string":
		var s string
		if v[0] != '"' || json.Unmarshal(v, &s) != nil {
			return "", false, wrong
		}
		return s, true, nil
	case "boolean":
		var b bool
		if (v[0] != 't' && v[0] != 'f') || json.Unmarshal(v, &b) != nil {
			return "", false, wrong
		}
		if b {
			return f.trueText, true, nil
		}
		return f.falseText, f.falseText != "", nil
	default: // integer, number
		if v[0] != '-' && (v[0] < '0' || v[0] > '9') {
			return "", false, wrong
		}
		n, perr := parseScalarNumber(v)
		if perr != nil || (want == "integer" && !n.IsInt()) {
			return "", false, wrong
		}
		var num json.Number
		if json.Unmarshal(v, &num) != nil {
			return "", false, wrong
		}
		return num.String(), true, nil
	}
}

func article(t string) string {
	switch t {
	case "integer":
		return "an integer"
	case "boolean":
		return "true or false"
	case "number":
		return "a number"
	}
	return "text"
}
