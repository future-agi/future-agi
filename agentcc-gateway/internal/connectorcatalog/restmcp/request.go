package restmcp

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"sort"
	"strings"
)

// userAgent is sent on every vendor request.
const userAgent = "agentcc-connectors/1"

// argError is a tool call whose arguments the runtime cannot send: the
// caller (the model) gets it as an isError result and can correct itself.
// A refusal by the inputSchema validator (validate.go) also names the failing
// keyword and the JSON pointer where it failed.
type argError struct {
	msg              string
	keyword, pointer string // set only by schemaError
}

func (e *argError) Error() string { return e.msg }

func argErrorf(format string, args ...any) *argError {
	return &argError{msg: fmt.Sprintf(format, args...)}
}

// request is a vendor request before its origin is chosen.
type request struct {
	method string
	path   string // escaped, from operation.path
	query  []queryParam
	body   []byte // nil: no body
	ctype  string // the body's Content-Type
}

type queryParam struct{ name, value string }

// buildRequest places the arguments by the generator's request contract: {name} in
// operation.path is that input, one percent-encoded segment; the body input
// is the JSON body, or the form body of a form tool (form.go); every other input is a query parameter under its
// x-wireName, an array as one parameter per element; a const input is sent
// with its value whether or not the caller gave it. An argument the schema
// does not define, a missing required one, or a value that cannot be placed
// is refused.
func (t *Tool) buildRequest(args map[string]json.RawMessage) (*request, error) {
	for name := range args {
		if t.schema.inputs[name] == nil {
			// The name is the caller's and is not repeated: it may hold an
			// address or anything else the caller put there.
			return nil, argErrorf("unknown argument: %s takes %s", t.Name, strings.Join(t.schema.names(), ", "))
		}
	}
	values := map[string]json.RawMessage{}
	for name, in := range t.schema.inputs {
		v, given := args[name]
		if given && isNull(v) {
			given = false
		}
		if in.constVal != nil {
			if given && !jsonEqual(v, in.constVal) {
				return nil, argErrorf("argument %q must be %s", name, in.constVal)
			}
			// A value the caller gave is sent as given: it is what the call,
			// and an approval of it, carries. Only an input the caller left
			// out (the gateway refuses that for an approval-gated call) is
			// sent as the const.
			if !given {
				v, given = in.constVal, true
			}
		}
		if given {
			if err := in.validateScalar(v); err != nil {
				return nil, err
			}
			values[name] = v
		}
	}
	for _, name := range t.schema.required {
		if _, ok := values[name]; !ok {
			return nil, argErrorf("missing required argument %q", name)
		}
	}
	// A query or path argument outside its enum, or whose text does not
	// match its pattern, is not placed; inputs are read in name order, so the
	// same call is always refused the same way.
	for _, name := range t.schema.names() {
		in := t.schema.inputs[name]
		v, ok := values[name]
		if !ok || name == bodyInput || in.constVal != nil || in.check == nil {
			continue
		}
		if err := in.check.validate(v, pointerTo("", name)); err != nil {
			return nil, err
		}
	}
	// The body is checked against its schema at every depth, so nothing the
	// body schema forbids is sent. Query and path arguments are checked only
	// as above and by validateScalar: their minLength, maxLength, uniqueItems
	// or allOf are not enforced.
	if err := t.schema.validateArguments(values); err != nil {
		return nil, err
	}
	req := &request{method: t.method}
	path := t.path
	for _, name := range t.pathParams {
		if pattern := t.reserved[name]; pattern != nil {
			seg, err := resourcePath(name, values[name], pattern)
			if err != nil {
				return nil, err
			}
			path = strings.ReplaceAll(path, "{+"+name+"}", seg)
			// A mixed ordinary/reserved occurrence must remain a single segment.
		}
		seg, err := pathSegment(name, values[name])
		if err != nil {
			return nil, err
		}
		path = strings.ReplaceAll(path, "{"+name+"}", seg)
	}
	req.path = path
	names := make([]string, 0, len(values))
	for name := range values {
		names = append(names, name)
	}
	sort.Strings(names)
	var bodyFields map[string]json.RawMessage
	for _, name := range names {
		v := values[name]
		switch {
		case contains(t.pathParams, name):
		case name == bodyInput:
			if t.schema.graphql != "" {
				b, err := graphQLBody(v, t.schema.graphql)
				if err != nil {
					return nil, err
				}
				req.body, req.ctype = b, contentTypeJSON
				continue
			}
			if t.schema.form != nil {
				b, err := t.schema.form.encode(v)
				if err != nil {
					return nil, err
				}
				req.body, req.ctype = b, contentTypeForm
				continue
			}
			var buf bytes.Buffer
			if err := json.Compact(&buf, v); err != nil {
				return nil, argErrorf("argument %q is not valid JSON", name)
			}
			req.body, req.ctype = buf.Bytes(), contentTypeJSON
		case t.schema.inputs[bodyInput] == nil &&
			(t.method == http.MethodPost || t.method == http.MethodPut || t.method == http.MethodPatch) &&
			contains(t.schema.inputs[name].types, "object"):
			if bodyFields == nil {
				bodyFields = make(map[string]json.RawMessage)
			}
			var compact bytes.Buffer
			if err := json.Compact(&compact, v); err != nil {
				return nil, argErrorf("argument %q is not valid JSON", name)
			}
			bodyFields[t.schema.inputs[name].wireName] = compact.Bytes()
		default:
			params, err := queryValues(t.schema.inputs[name].wireName, name, v)
			if err != nil {
				return nil, err
			}
			req.query = append(req.query, params...)
		}
	}
	if len(bodyFields) > 0 {
		b, err := json.Marshal(bodyFields)
		if err != nil {
			return nil, argErrorf("encoding request body: %v", err)
		}
		req.body, req.ctype = b, contentTypeJSON
	}
	if t.schema.contentType != "" {
		req.ctype = t.schema.contentType
	}
	return req, nil
}

// validateScalar checks numeric/boolean declarations, not full JSON Schema.
// Other standalone types keep legacy placement; containers in checked unions
// are shallow matches. A type name JSON Schema does not define is refused
// when the schema is compiled (parseInputSchema), so none reaches here.
func (in *input) validateScalar(v json.RawMessage) error {
	checked := contains(in.types, "integer") || contains(in.types, "number") || contains(in.types, "boolean")
	if !checked && in.minimum == nil && in.maximum == nil {
		return nil
	}
	v = bytes.TrimSpace(v)
	if isNull(v) { // Only a substituted const can reach here as null.
		return nil
	}
	if len(v) == 0 || !json.Valid(v) {
		return argErrorf("argument %q is not valid JSON", in.name)
	}
	matched := !checked
	if v[0] == '-' || (v[0] >= '0' && v[0] <= '9') {
		n, err := parseScalarNumber(v)
		if err != nil {
			return argErrorf("argument %q: %v", in.name, err)
		}
		matched = matched || contains(in.types, "number") || (contains(in.types, "integer") && n.IsInt())
		if (in.minimum != nil && n.Cmp(in.minimum) < 0) || (in.maximum != nil && n.Cmp(in.maximum) > 0) {
			return argErrorf("argument %q is outside its numeric bounds", in.name)
		}
	} else {
		switch v[0] {
		case '"':
			matched = matched || contains(in.types, "string")
		case 't', 'f':
			matched = matched || contains(in.types, "boolean")
		case '[':
			matched = matched || contains(in.types, "array")
		case '{':
			matched = matched || contains(in.types, "object")
		}
	}
	if !matched {
		return argErrorf("argument %q must match declared type %s", in.name, strings.Join(in.types, " or "))
	}
	return nil
}

// pathSegment is one path input as a percent-encoded segment. Only strings
// and numbers are placed, and "." and ".." are refused: they would change
// which resource the path names.
func pathSegment(name string, v json.RawMessage) (string, error) {
	text, ok := scalarText(v)
	if !ok {
		return "", argErrorf("argument %q must be a string or a number", name)
	}
	if text == "" || text == "." || text == ".." {
		return "", argErrorf("argument %q must name a resource, not be empty, \".\" or \"..\"", name)
	}
	return url.PathEscape(text), nil
}

// queryValues is one query input: a scalar as one parameter, an array of
// scalars as one parameter per element.
func queryValues(wire, name string, v json.RawMessage) ([]queryParam, error) {
	if text, ok := scalarText(v); ok {
		return []queryParam{{wire, text}}, nil
	}
	var items []json.RawMessage
	if json.Unmarshal(v, &items) == nil {
		out := make([]queryParam, 0, len(items))
		for _, it := range items {
			text, ok := scalarText(it)
			if !ok {
				return nil, argErrorf("argument %q: each element must be a string, a number or a boolean", name)
			}
			out = append(out, queryParam{wire, text})
		}
		return out, nil
	}
	return nil, argErrorf("argument %q must be a string, a number, a boolean or a list of them", name)
}

// scalarText is a JSON string's text, or a number's or boolean's literal.
func scalarText(v json.RawMessage) (string, bool) {
	v = bytes.TrimSpace(v)
	if len(v) == 0 {
		return "", false
	}
	switch v[0] {
	case '"':
		var s string
		if json.Unmarshal(v, &s) != nil {
			return "", false
		}
		return s, true
	case 't', 'f':
		var b bool
		if json.Unmarshal(v, &b) != nil {
			return "", false
		}
		return string(v), true
	case '{', '[', 'n':
		return "", false
	}
	var n json.Number
	if json.Unmarshal(v, &n) != nil {
		return "", false
	}
	return n.String(), true
}

func isNull(v json.RawMessage) bool { return string(bytes.TrimSpace(v)) == "null" }

// jsonEqual is whether a and b are the same JSON value: numbers compared as
// exact decimals (never through float64, which equates distinct integers
// past 2^53), strings by their decoded text, object members in any order.
func jsonEqual(a, b json.RawMessage) bool {
	x, err := parseInstance(a, 1)
	if err != nil || x.flag != "" {
		return false
	}
	y, err := parseInstance(b, 1)
	if err != nil || y.flag != "" {
		return false
	}
	return x.canonical() == y.canonical()
}

// encodeQuery writes the parameters in order. Names keep "$" (an OData
// option such as Graph's $top): RFC 3986 allows it in a query, and some
// vendors read the name only unescaped.
func encodeQuery(params []queryParam) string {
	var b strings.Builder
	for i, p := range params {
		if i > 0 {
			b.WriteByte('&')
		}
		b.WriteString(strings.ReplaceAll(url.QueryEscape(p.name), "%24", "$"))
		b.WriteByte('=')
		b.WriteString(url.QueryEscape(p.value))
	}
	return b.String()
}

// httpRequest is the vendor request at base (the tool's origin, or its
// replay), with the credential placed.
func (r *request) httpRequest(ctx context.Context, base string, cred *credential) (*http.Request, error) {
	params := append([]queryParam(nil), r.query...)
	if cred != nil {
		names := make([]string, 0, len(cred.query))
		for n := range cred.query {
			names = append(names, n)
		}
		sort.Strings(names)
		for _, n := range names {
			for _, v := range cred.query[n] {
				params = append(params, queryParam{n, v})
			}
		}
	}
	target := base + r.path
	if q := encodeQuery(params); q != "" {
		target += "?" + q
	}
	var body *bytes.Reader
	if r.body != nil {
		body = bytes.NewReader(r.body)
	}
	var req *http.Request
	var err error
	if body != nil {
		req, err = http.NewRequestWithContext(ctx, r.method, target, body)
	} else {
		req, err = http.NewRequestWithContext(ctx, r.method, target, nil)
	}
	if err != nil {
		return nil, fmt.Errorf("the request could not be built") // never echo target: it may hold a query credential
	}
	// The path is resolved against the fixed base; whatever the path held, the
	// request must still name the base's scheme and authority, with no user
	// info, before anything is dialled.
	if want, perr := url.Parse(base); perr != nil || req.URL.Scheme != want.Scheme || req.URL.Host != want.Host || req.URL.User != nil {
		return nil, fmt.Errorf("the request could not be built")
	}
	accept := "application/json"
	if r.ctype == "application/vnd.api+json" {
		accept = r.ctype
	}
	req.Header.Set("Accept", accept)
	req.Header.Set("User-Agent", userAgent)
	if r.body != nil {
		ctype := r.ctype
		if ctype == "" {
			ctype = contentTypeJSON
		}
		req.Header.Set("Content-Type", ctype)
	}
	if cred != nil {
		for k, vs := range cred.header {
			if http.CanonicalHeaderKey(k) == http.CanonicalHeaderKey("X-Agentcc-QuickBooks-RealmId") {
				continue
			}
			req.Header[k] = append([]string(nil), vs...)
		}
	}
	return req, nil
}
