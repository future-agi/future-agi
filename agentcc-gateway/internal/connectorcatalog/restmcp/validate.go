package restmcp

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math/big"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"unicode/utf8"
)

// Before a call is sent, its body argument (as buildRequest places it) is
// checked against the body input's schema, at every depth; buildRequest
// checks the other, top-level inputs itself (their type, minimum and maximum
// in validateScalar, their enum and pattern in paramCheck, below; no other
// keyword of theirs), and callTool refuses a name given twice in the
// arguments object.
// The schema is compiled once, when the catalog is compiled, into a vschema
// tree; a schema that uses an assertion the runtime does not check is refused
// there, so no tool is served with a check it silently skips.
//
// A refusal names the JSON Schema keyword that failed and an RFC 6901 pointer
// from the arguments root. The pointer holds only property names the schema
// declares and array indices, never a name the caller made up, and no
// refusal quotes a value.

const (
	// maxArgumentDepth bounds how deeply the arguments nest; the arguments
	// object itself is level 1.
	maxArgumentDepth = 64
	// maxArgumentValues bounds how many JSON values the body holds, so the
	// tree the validator reads stays small (a request is at most 4 MiB, which
	// could otherwise be millions of values).
	maxArgumentValues = 100_000
	// maxSchemaDepth bounds how deeply an inputSchema nests schemas.
	maxSchemaDepth = 128

	codeInvalidArguments = "invalid_arguments"
	kwDuplicateKey       = "duplicateKey"
	kwDepth              = "depth"
	kwSize               = "size"
	kwAdditional         = "additionalProperties"
)

// schemaError is an argument refusal by the validator: the failing keyword
// and where, as an *argError so callTool reports it like every other.
func schemaError(keyword, pointer string) *argError {
	return &argError{msg: fmt.Sprintf("%s: %s at %q", codeInvalidArguments, keyword, pointer),
		keyword: keyword, pointer: pointer}
}

// pointerTo appends one reference token to an RFC 6901 pointer.
func pointerTo(ptr, token string) string {
	if strings.ContainsAny(token, "~/") {
		token = strings.ReplaceAll(strings.ReplaceAll(token, "~", "~0"), "/", "~1")
	}
	return ptr + "/" + token
}

// ---- the instance: arguments as an ordered tree ----

type jkind uint8

const (
	jNull jkind = iota
	jBool
	jNumber
	jString
	jArray
	jObject
)

// jnode is one JSON value of the arguments. Objects keep their members in
// document order, duplicates included, so a repeated name is seen.
type jnode struct {
	kind  jkind
	text  string // a string's value, or a number's literal
	b     bool
	keys  []string // an object's member names, in document order
	vals  []*jnode // an object's member values, or an array's items
	index map[string]int
	dup   bool   // an object that names a member twice
	deep  bool   // a container nested beyond maxArgumentDepth; its contents are not kept
	flag  string // the first of duplicateKey or depth in this subtree, or ""

	rat    *big.Rat
	ratSet bool
}

func (n *jnode) setFlag(f string) {
	if n.flag == "" {
		n.flag = f
	}
}

// member is the value of the object member name (its first occurrence).
func (n *jnode) member(name string) (*jnode, bool) {
	i, ok := n.index[name]
	if !ok {
		return nil, false
	}
	return n.vals[i], true
}

func (n *jnode) add(key string, v *jnode) {
	if n.index == nil {
		n.index = map[string]int{}
	}
	if _, dup := n.index[key]; dup {
		n.dup = true
		n.setFlag(kwDuplicateKey)
	} else {
		n.index[key] = len(n.keys)
	}
	n.keys = append(n.keys, key)
	n.vals = append(n.vals, v)
	n.setFlag(v.flag)
}

// number is the exact value of a number, or nil when it is beyond what the
// runtime evaluates (parseScalarNumber's bounds).
func (n *jnode) number() *big.Rat {
	if !n.ratSet {
		n.ratSet = true
		n.rat, _ = parseScalarNumber(json.RawMessage(n.text))
	}
	return n.rat
}

// parseInstance reads one JSON value whose containers start at level depth.
// A container deeper than maxArgumentDepth is skipped, not kept, and flagged.
// More than maxArgumentValues values is errTooManyValues.
func parseInstance(raw []byte, depth int) (*jnode, error) {
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	budget := maxArgumentValues
	n, err := parseValue(dec, depth, &budget)
	if err != nil {
		return nil, err
	}
	if _, err := dec.Token(); err != io.EOF {
		return nil, errors.New("trailing data after the value")
	}
	return n, nil
}

var errTooManyValues = errors.New("too many values")

func parseValue(dec *json.Decoder, depth int, budget *int) (*jnode, error) {
	if *budget--; *budget < 0 {
		return nil, errTooManyValues
	}
	tok, err := dec.Token()
	if err != nil {
		return nil, err
	}
	switch v := tok.(type) {
	case nil:
		return &jnode{kind: jNull}, nil
	case bool:
		return &jnode{kind: jBool, b: v}, nil
	case json.Number:
		return &jnode{kind: jNumber, text: string(v)}, nil
	case string:
		return &jnode{kind: jString, text: v}, nil
	case json.Delim:
		n := &jnode{kind: jArray}
		if v == '{' {
			n.kind = jObject
		} else if v != '[' {
			return nil, errors.New("unexpected delimiter")
		}
		if depth > maxArgumentDepth {
			n.deep = true
			n.flag = kwDepth
			return n, skipContainer(dec)
		}
		for dec.More() {
			var key string
			if n.kind == jObject {
				kt, err := dec.Token()
				if err != nil {
					return nil, err
				}
				var ok bool
				if key, ok = kt.(string); !ok {
					return nil, errors.New("an object member has no name")
				}
			}
			child, err := parseValue(dec, depth+1, budget)
			if err != nil {
				return nil, err
			}
			if n.kind == jObject {
				n.add(key, child)
			} else {
				n.vals = append(n.vals, child)
				n.setFlag(child.flag)
			}
		}
		if _, err := dec.Token(); err != nil { // the closing delimiter
			return nil, err
		}
		return n, nil
	}
	return nil, errors.New("unexpected token")
}

// skipContainer reads past the container whose opening delimiter was just
// read.
func skipContainer(dec *json.Decoder) error {
	for open := 1; open > 0; {
		tok, err := dec.Token()
		if err != nil {
			return err
		}
		if d, ok := tok.(json.Delim); ok {
			if d == '{' || d == '[' {
				open++
			} else {
				open--
			}
		}
	}
	return nil
}

// canonical writes a value so that two JSON-equal values (numbers compared
// numerically, object members in any order) write the same text. Its length
// is linear in the value's.
func (n *jnode) canonical() string {
	var b strings.Builder
	n.writeCanonical(&b)
	return b.String()
}

func (n *jnode) writeCanonical(b *strings.Builder) {
	switch n.kind {
	case jNull:
		b.WriteByte('n')
	case jBool:
		if n.b {
			b.WriteByte('t')
		} else {
			b.WriteByte('f')
		}
	case jNumber:
		b.WriteByte('d')
		b.WriteString(canonicalNumber(n.text))
	case jString:
		b.WriteString(strconv.Quote(n.text))
	case jArray:
		b.WriteByte('[')
		for i, v := range n.vals {
			if i > 0 {
				b.WriteByte(',')
			}
			v.writeCanonical(b)
		}
		b.WriteByte(']')
	case jObject:
		order := make([]int, len(n.keys))
		for i := range order {
			order[i] = i
		}
		sort.SliceStable(order, func(x, y int) bool { return n.keys[order[x]] < n.keys[order[y]] })
		b.WriteByte('{')
		for i, at := range order {
			if i > 0 {
				b.WriteByte(',')
			}
			b.WriteString(strconv.Quote(n.keys[at]))
			b.WriteByte(':')
			n.vals[at].writeCanonical(b)
		}
		b.WriteByte('}')
	}
}

// canonicalNumber writes a JSON number literal as sign, significant digits
// and the decimal point's position (0.D x 10^p), so 1, 1.0, 10e-1 and
// 0.1e1 all write "1e1". The work is linear in the literal.
func canonicalNumber(lit string) string {
	s := lit
	neg := strings.HasPrefix(s, "-")
	s = strings.TrimPrefix(s, "-")
	var exp int64
	if at := strings.IndexAny(s, "eE"); at >= 0 {
		e, err := strconv.ParseInt(strings.TrimPrefix(s[at+1:], "+"), 10, 64)
		if err != nil || e > 1<<60 || e < -(1<<60) {
			return "x" + lit // beyond any exact comparison: compared as written
		}
		exp, s = e, s[:at]
	}
	intPart, frac, _ := strings.Cut(s, ".")
	digits := intPart + frac
	point := int64(len(intPart))
	trimmed := strings.TrimLeft(digits, "0")
	point -= int64(len(digits) - len(trimmed))
	trimmed = strings.TrimRight(trimmed, "0")
	if trimmed == "" {
		return "0"
	}
	out := trimmed + "e" + strconv.FormatInt(exp+point, 10)
	if neg {
		out = "-" + out
	}
	return out
}

// ---- the schema ----

type typeSet uint8

const (
	tNull typeSet = 1 << iota
	tBoolean
	tObject
	tArray
	tNumber
	tString
	tInteger
)

var typeBits = map[string]typeSet{"null": tNull, "boolean": tBoolean, "object": tObject, "array": tArray,
	"number": tNumber, "string": tString, "integer": tInteger}

// objectKeywords and arrayKeywords imply their type on a schema with no
// "type" (compileSchema).
var (
	objectKeywords = map[string]bool{"properties": true, "additionalProperties": true, "required": true,
		"dependentRequired": true, "minProperties": true, "maxProperties": true}
	arrayKeywords = map[string]bool{"items": true, "minItems": true, "maxItems": true, "uniqueItems": true}
)

// annotationKeywords carry no assertion: the validator ignores them, as it
// ignores every x- keyword.
var annotationKeywords = map[string]bool{
	"description": true, "title": true, "default": true, "examples": true, "format": true, "deprecated": true,
	"readOnly": true, "writeOnly": true, "$comment": true, "$schema": true, "$id": true,
	"contentEncoding": true, "contentMediaType": true, "nullable": true,
	// Definitions are only read through $ref, which is refused: unreferenced,
	// they assert nothing.
	"$defs": true, "definitions": true,
}

// vschema is one compiled schema.
type vschema struct {
	never string // a false schema: the keyword it was reached by; "" otherwise

	types typeSet // 0: any type

	props     map[string]*vschema
	propNames []string // sorted
	closed    bool     // additionalProperties: false
	addl      *vschema // additionalProperties as a schema
	required  []string
	depReq    map[string][]string // dependentRequired
	depNames  []string            // its keys, sorted
	minProps  int64
	maxProps  int64

	items    *vschema
	minItems int64
	maxItems int64
	unique   bool

	hasConst   bool
	constValue string // canonical
	enum       map[string]bool

	minLength int64
	maxLength int64
	pattern   *regexp.Regexp

	minimum, maximum, exMinimum, exMaximum, multipleOf *big.Rat

	allOf, anyOf, oneOf []*vschema
	not                 *vschema
}

// compileValidator compiles the schema raw, found at the JSON pointer at of a
// tool's inputSchema. It refuses a schema that uses an assertion keyword it
// does not implement.
func compileValidator(raw json.RawMessage, at string) (*vschema, error) {
	if len(bytes.TrimSpace(raw)) == 0 {
		raw = json.RawMessage(`{"type":"object"}`)
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	var v any
	if err := dec.Decode(&v); err != nil {
		return nil, fmt.Errorf("inputSchema is not JSON")
	}
	return compileSchema(v, at, "false", 0)
}

func compileSchema(v any, at, via string, depth int) (*vschema, error) {
	if depth > maxSchemaDepth {
		return nil, &schemaCompileError{fmt.Sprintf("inputSchema nests schemas more than %d deep", maxSchemaDepth)}
	}
	where := func() string {
		if at == "" {
			return "the inputSchema root"
		}
		return at
	}
	s := &vschema{minProps: -1, maxProps: -1, minItems: -1, maxItems: -1, minLength: -1, maxLength: -1}
	switch t := v.(type) {
	case bool:
		if !t {
			s.never = via
		}
		return s, nil
	case map[string]any:
		keys := make([]string, 0, len(t))
		for k := range t {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		for _, k := range keys {
			if strings.HasPrefix(k, "x-") || annotationKeywords[k] {
				continue
			}
			if err := s.compileKeyword(k, t[k], at, depth); err != nil {
				var inner *schemaCompileError
				if errors.As(err, &inner) {
					return nil, err // a nested schema's refusal, which says where already
				}
				return nil, &schemaCompileError{fmt.Sprintf("inputSchema %s at %s: %v", k, where(), err)}
			}
		}
		// A schema with object or array keywords and no type is read as that
		// type: JSON Schema would let any other value through it, so a closed
		// object written without "type" would close nothing (Mailjet's
		// Messages and To items once let a nested list or a string past).
		if _, typed := t["type"]; !typed {
			for _, k := range keys {
				switch {
				case objectKeywords[k]:
					s.types |= tObject
				case arrayKeywords[k]:
					s.types |= tArray
				}
			}
		}
		return s, nil
	}
	return nil, &schemaCompileError{fmt.Sprintf("inputSchema at %s is neither an object nor a boolean", where())}
}

// schemaCompileError is why an inputSchema is not served; it names the
// keyword and where in the schema it sits.
type schemaCompileError struct{ msg string }

func (e *schemaCompileError) Error() string { return e.msg }

func (s *vschema) compileKeyword(k string, val any, at string, depth int) error {
	sub := func(v any, path string) (*vschema, error) { return compileSchema(v, path, k, depth+1) }
	switch k {
	case "type":
		names, ok := stringList(val)
		if one, isOne := val.(string); isOne {
			names, ok = []string{one}, true
		}
		if !ok || len(names) == 0 {
			return errors.New("is not a type name or a list of them")
		}
		for _, name := range names {
			bit, known := typeBits[name]
			if !known {
				// A type name JSON Schema does not define would leave the
				// value's type unchecked, so the tool is not served. The name
				// is not repeated.
				return errUnknownTypeName
			}
			s.types |= bit
		}
	case "properties":
		m, ok := val.(map[string]any)
		if !ok {
			return errors.New("is not an object of schemas")
		}
		s.props = map[string]*vschema{}
		for name, v := range m { // keys here are names, x- ones included
			c, err := sub(v, pointerTo(at+"/properties", name))
			if err != nil {
				return err
			}
			s.props[name] = c
			s.propNames = append(s.propNames, name)
		}
		sort.Strings(s.propNames)
	case "additionalProperties":
		switch t := val.(type) {
		case bool:
			s.closed = !t
		default:
			c, err := sub(t, at+"/additionalProperties")
			if err != nil {
				return err
			}
			s.addl = c
		}
	case "items":
		if _, isList := val.([]any); isList {
			return errors.New("is a list of schemas, which the runtime does not check")
		}
		c, err := sub(val, at+"/items")
		if err != nil {
			return err
		}
		s.items = c
	case "not":
		c, err := sub(val, at+"/not")
		if err != nil {
			return err
		}
		s.not = c
	case "allOf", "anyOf", "oneOf":
		list, ok := val.([]any)
		if !ok || len(list) == 0 {
			return errors.New("is not a non-empty list of schemas")
		}
		out := make([]*vschema, len(list))
		for i, v := range list {
			c, err := sub(v, at+"/"+k+"/"+strconv.Itoa(i))
			if err != nil {
				return err
			}
			out[i] = c
		}
		switch k {
		case "allOf":
			s.allOf = out
		case "anyOf":
			s.anyOf = out
		default:
			s.oneOf = out
		}
	case "required":
		names, ok := stringList(val)
		if !ok {
			return errors.New("is not a list of names")
		}
		s.required = names
	case "dependentRequired":
		m, ok := val.(map[string]any)
		if !ok {
			return errors.New("is not an object of name lists")
		}
		s.depReq = map[string][]string{}
		for name, v := range m { // keys here are names
			names, ok := stringList(v)
			if !ok {
				return errors.New("is not an object of name lists")
			}
			s.depReq[name] = names
			s.depNames = append(s.depNames, name)
		}
		sort.Strings(s.depNames)
	case "minItems", "maxItems", "minLength", "maxLength", "minProperties", "maxProperties":
		n, ok := nonNegative(val)
		if !ok {
			return errors.New("is not a non-negative integer")
		}
		*map[string]*int64{"minItems": &s.minItems, "maxItems": &s.maxItems, "minLength": &s.minLength,
			"maxLength": &s.maxLength, "minProperties": &s.minProps, "maxProperties": &s.maxProps}[k] = n
	case "uniqueItems":
		b, ok := val.(bool)
		if !ok {
			return errors.New("is not true or false")
		}
		s.unique = b
	case "const":
		c, err := canonicalSchemaValue(val)
		if err != nil {
			return err
		}
		s.hasConst, s.constValue = true, c
	case "enum":
		list, ok := val.([]any)
		if !ok {
			return errors.New("is not a list")
		}
		s.enum = map[string]bool{}
		for _, v := range list {
			c, err := canonicalSchemaValue(v)
			if err != nil {
				return err
			}
			s.enum[c] = true
		}
	case "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf":
		num, ok := val.(json.Number)
		if !ok {
			return errors.New("is not a number")
		}
		r, err := parseScalarNumber(json.RawMessage(num))
		if err != nil {
			return err
		}
		if k == "multipleOf" && r.Sign() <= 0 {
			return errors.New("is not greater than 0")
		}
		*map[string]**big.Rat{"minimum": &s.minimum, "maximum": &s.maximum, "exclusiveMinimum": &s.exMinimum,
			"exclusiveMaximum": &s.exMaximum, "multipleOf": &s.multipleOf}[k] = r
	case "pattern":
		p, ok := val.(string)
		if !ok {
			return errors.New("is not a string")
		}
		re, err := regexp.Compile(p)
		if err != nil {
			return errors.New("is not a regular expression the runtime can run (RE2)")
		}
		s.pattern = re
	default:
		return errors.New("is a keyword the runtime does not check, so the tool is not served")
	}
	return nil
}

// errUnknownTypeName refuses a "type" that names a type JSON Schema does not
// define; it does not repeat the name.
var errUnknownTypeName = errors.New("names a type JSON Schema does not define, so the tool is not served")

func stringList(v any) ([]string, bool) {
	list, ok := v.([]any)
	if !ok {
		return nil, false
	}
	out := make([]string, len(list))
	for i, e := range list {
		if out[i], ok = e.(string); !ok {
			return nil, false
		}
	}
	return out, true
}

func nonNegative(v any) (int64, bool) {
	num, ok := v.(json.Number)
	if !ok {
		return 0, false
	}
	r, err := parseScalarNumber(json.RawMessage(num))
	if err != nil || !r.IsInt() || r.Sign() < 0 || !r.Num().IsInt64() {
		return 0, false
	}
	return r.Num().Int64(), true
}

// canonicalSchemaValue is a const or enum value of the schema, canonical.
func canonicalSchemaValue(v any) (string, error) {
	raw, err := json.Marshal(v)
	if err != nil {
		return "", err
	}
	n, err := parseInstance(raw, 1)
	if err != nil || n.flag != "" {
		return "", errors.New("holds a value the runtime cannot compare")
	}
	return n.canonical(), nil
}

// ---- validation ----

// validateArguments checks the body argument, as it will be placed, against
// the body input's schema at every depth. values are the placed top-level
// arguments by name; buildRequest has checked the others already. A body that
// is the schema's own const is not the caller's and is placed as declared.
func (s *inputSchema) validateArguments(values map[string]json.RawMessage) error {
	v, ok := values[bodyInput]
	if s.check == nil || !ok {
		return nil
	}
	if in := s.inputs[bodyInput]; in != nil && in.constVal != nil {
		return nil
	}
	ptr := pointerTo("", bodyInput)
	n, err := parseInstance(v, 2)
	if errors.Is(err, errTooManyValues) {
		return schemaError(kwSize, ptr)
	}
	if err != nil {
		return argErrorf("argument %q is not valid JSON", bodyInput)
	}
	if s.form != nil && n.kind == jObject {
		n = withoutNulls(n, "") // a form leaves a null field out: it is absent
	}
	if s.graphql != "" && n.kind == jObject {
		n = withoutNulls(n, "variables") // graphQLBody leaves null variables out
	}
	if n.flag != "" {
		if err := structural(n, []*vschema{s.check}, ptr); err != nil {
			return err
		}
	}
	if err := s.check.validate(n, ptr); err != nil {
		return err
	}
	if err := s.refuseCredentialNames(n, ptr); err != nil {
		return err
	}
	return nil
}

// withoutNulls is an object without its null members; a name it gives twice
// is still refused.
// With only set, only that member is dropped when it is null.
func withoutNulls(n *jnode, only string) *jnode {
	out := &jnode{kind: jObject}
	for i, k := range n.keys {
		if n.vals[i].kind != jNull || (only != "" && k != only) {
			out.add(k, n.vals[i])
		}
	}
	if n.dup {
		out.dup = true
		out.setFlag(kwDuplicateKey)
	}
	return out
}

// expand is the schemas with every allOf, anyOf and oneOf branch under them:
// all the schemas that may declare a property of the same value.
func expand(ss []*vschema) []*vschema {
	var out []*vschema
	var walk func(*vschema)
	walk = func(s *vschema) {
		if s == nil {
			return
		}
		out = append(out, s)
		for _, list := range [][]*vschema{s.allOf, s.anyOf, s.oneOf} {
			for _, c := range list {
				walk(c)
			}
		}
	}
	for _, s := range ss {
		walk(s)
	}
	return out
}

// structural finds the first duplicate name or over-deep container in a
// flagged tree: declared members in name order, then undeclared ones in
// document order, items in index order. The pointer follows declared names
// only; under a name the schema does not declare, the containing object is
// named.
func structural(n *jnode, ss []*vschema, ptr string) *argError {
	if n.deep {
		return schemaError(kwDepth, ptr)
	}
	ss = expand(ss)
	switch n.kind {
	case jObject:
		if n.dup {
			return schemaError(kwDuplicateKey, ptr)
		}
		declared := map[string][]*vschema{}
		for _, s := range ss {
			for name, c := range s.props {
				declared[name] = append(declared[name], c)
			}
		}
		names := make([]string, 0, len(declared))
		for name := range declared {
			names = append(names, name)
		}
		sort.Strings(names)
		for _, name := range names {
			if v, ok := n.member(name); ok && v.flag != "" {
				return structural(v, declared[name], pointerTo(ptr, name))
			}
		}
		for i, k := range n.keys {
			if _, ok := declared[k]; !ok && n.vals[i].flag != "" {
				return schemaError(n.vals[i].flag, ptr)
			}
		}
	case jArray:
		var items []*vschema
		for _, s := range ss {
			if s.items != nil {
				items = append(items, s.items)
			}
		}
		for i, v := range n.vals {
			if v.flag != "" {
				return structural(v, items, ptr+"/"+strconv.Itoa(i))
			}
		}
	}
	return schemaError(n.flag, ptr)
}

func (t typeSet) matches(n *jnode) bool {
	switch n.kind {
	case jNull:
		return t&tNull != 0
	case jBool:
		return t&tBoolean != 0
	case jString:
		return t&tString != 0
	case jArray:
		return t&tArray != 0
	case jObject:
		return t&tObject != 0
	case jNumber:
		if t&tNumber != 0 {
			return true
		}
		if t&tInteger != 0 {
			r := n.number()
			return r != nil && r.IsInt()
		}
	}
	return false
}

// validate checks n against s; the first failure wins.
func (s *vschema) validate(n *jnode, ptr string) *argError {
	if s.never != "" {
		return schemaError(s.never, ptr)
	}
	if s.types != 0 && !s.types.matches(n) {
		return schemaError("type", ptr)
	}
	if s.hasConst || s.enum != nil {
		c := n.canonical()
		if s.hasConst && c != s.constValue {
			return schemaError("const", ptr)
		}
		if s.enum != nil && !s.enum[c] {
			return schemaError("enum", ptr)
		}
	}
	var err *argError
	switch n.kind {
	case jString:
		err = s.validateString(n, ptr)
	case jNumber:
		err = s.validateNumber(n, ptr)
	case jArray:
		err = s.validateArray(n, ptr)
	case jObject:
		err = s.validateObject(n, ptr)
	}
	if err != nil {
		return err
	}
	for _, c := range s.allOf {
		if err := c.validate(n, ptr); err != nil {
			return err
		}
	}
	if s.anyOf != nil {
		ok := false
		for _, c := range s.anyOf {
			if c.validate(n, ptr) == nil {
				ok = true
				break
			}
		}
		if !ok {
			return schemaError("anyOf", ptr)
		}
	}
	if s.oneOf != nil {
		passed := 0
		for _, c := range s.oneOf {
			if c.validate(n, ptr) == nil {
				if passed++; passed > 1 {
					break
				}
			}
		}
		if passed != 1 {
			return schemaError("oneOf", ptr)
		}
	}
	if s.not != nil && s.not.validate(n, ptr) == nil {
		return schemaError("not", ptr)
	}
	return nil
}

func (s *vschema) validateString(n *jnode, ptr string) *argError {
	if s.minLength >= 0 || s.maxLength >= 0 {
		length := int64(utf8.RuneCountInString(n.text))
		if s.minLength >= 0 && length < s.minLength {
			return schemaError("minLength", ptr)
		}
		if s.maxLength >= 0 && length > s.maxLength {
			return schemaError("maxLength", ptr)
		}
	}
	if s.pattern != nil && !s.pattern.MatchString(n.text) {
		return schemaError("pattern", ptr)
	}
	return nil
}

func (s *vschema) validateNumber(n *jnode, ptr string) *argError {
	checks := []struct {
		keyword string
		bound   *big.Rat
		fails   func(c int) bool // c is n compared with the bound
	}{
		{"minimum", s.minimum, func(c int) bool { return c < 0 }},
		{"exclusiveMinimum", s.exMinimum, func(c int) bool { return c <= 0 }},
		{"maximum", s.maximum, func(c int) bool { return c > 0 }},
		{"exclusiveMaximum", s.exMaximum, func(c int) bool { return c >= 0 }},
	}
	for _, c := range checks {
		if c.bound == nil {
			continue
		}
		r := n.number()
		if r == nil || c.fails(r.Cmp(c.bound)) {
			return schemaError(c.keyword, ptr)
		}
	}
	if s.multipleOf != nil {
		r := n.number()
		if r == nil || !new(big.Rat).Quo(r, s.multipleOf).IsInt() {
			return schemaError("multipleOf", ptr)
		}
	}
	return nil
}

func (s *vschema) validateArray(n *jnode, ptr string) *argError {
	count := int64(len(n.vals))
	if s.minItems >= 0 && count < s.minItems {
		return schemaError("minItems", ptr)
	}
	if s.maxItems >= 0 && count > s.maxItems {
		return schemaError("maxItems", ptr)
	}
	if s.unique && count > 1 {
		seen := make(map[string]struct{}, len(n.vals))
		for _, v := range n.vals {
			c := v.canonical()
			if _, dup := seen[c]; dup {
				return schemaError("uniqueItems", ptr)
			}
			seen[c] = struct{}{}
		}
	}
	if s.items != nil {
		for i, v := range n.vals {
			if err := s.items.validate(v, ptr+"/"+strconv.Itoa(i)); err != nil {
				return err
			}
		}
	}
	return nil
}

func (s *vschema) validateObject(n *jnode, ptr string) *argError {
	for _, name := range s.required {
		if _, ok := n.member(name); !ok {
			return schemaError("required", ptr)
		}
	}
	for _, name := range s.depNames {
		if _, ok := n.member(name); !ok {
			continue
		}
		for _, need := range s.depReq[name] {
			if _, ok := n.member(need); !ok {
				return schemaError("dependentRequired", ptr)
			}
		}
	}
	count := int64(len(n.keys))
	if s.minProps >= 0 && count < s.minProps {
		return schemaError("minProperties", ptr)
	}
	if s.maxProps >= 0 && count > s.maxProps {
		return schemaError("maxProperties", ptr)
	}
	for _, name := range s.propNames {
		if v, ok := n.member(name); ok {
			if err := s.props[name].validate(v, pointerTo(ptr, name)); err != nil {
				return err
			}
		}
	}
	if !s.closed && s.addl == nil {
		return nil
	}
	for i, k := range n.keys {
		if _, declared := s.props[k]; declared {
			continue
		}
		// An undeclared member: its name is the caller's, so the refusal
		// names the object that holds it.
		if s.closed || s.addl.validate(n.vals[i], ptr) != nil {
			return schemaError(kwAdditional, ptr)
		}
	}
	return nil
}

// ---- query and path arguments ----

// paramCheck is the enum and pattern of a query or path input (and of its
// items, for a list), checked before the argument is placed. Their other
// keywords are read by validateScalar (type, minimum, maximum) or not at all
// (minLength, maxLength, uniqueItems, allOf and the like).
type paramCheck struct {
	enum    map[string]bool // canonical values
	pattern *regexp.Regexp
	items   *paramCheck
}

// compileParamCheck reads the enum and pattern of one query or path input's
// schema, and of its items; nil when it declares neither.
func compileParamCheck(prop map[string]json.RawMessage, at string) (*paramCheck, error) {
	c := &paramCheck{}
	if raw, ok := prop["enum"]; ok {
		list, ok := decodeAny(raw).([]any)
		if !ok {
			return nil, &schemaCompileError{fmt.Sprintf("inputSchema enum at %s: is not a list", at)}
		}
		c.enum = map[string]bool{}
		for _, v := range list {
			canon, err := canonicalSchemaValue(v)
			if err != nil {
				return nil, &schemaCompileError{fmt.Sprintf("inputSchema enum at %s: %v", at, err)}
			}
			c.enum[canon] = true
		}
	}
	if raw, ok := prop["pattern"]; ok {
		var p string
		if err := json.Unmarshal(raw, &p); err != nil {
			return nil, &schemaCompileError{fmt.Sprintf("inputSchema pattern at %s: is not a string", at)}
		}
		re, err := regexp.Compile(p)
		if err != nil {
			return nil, &schemaCompileError{fmt.Sprintf("inputSchema pattern at %s: is not a regular expression the runtime can run (RE2)", at)}
		}
		c.pattern = re
	}
	if raw, ok := prop["items"]; ok {
		var items map[string]json.RawMessage
		if json.Unmarshal(raw, &items) == nil && items != nil {
			ic, err := compileParamCheck(items, at+"/items")
			if err != nil {
				return nil, err
			}
			c.items = ic
		}
	}
	if c.enum == nil && c.pattern == nil && c.items == nil {
		return nil, nil
	}
	return c, nil
}

// validate checks one placed query or path argument, or one item of it. The
// pattern is matched against the text that would be sent, whatever the JSON
// type of a scalar (a number in a path segment is text on the wire), and
// against each item of a list. A refusal names the keyword and the pointer
// (the declared input name and an index), never the value.
func (c *paramCheck) validate(v json.RawMessage, ptr string) *argError {
	if c.enum != nil {
		n, err := parseInstance(v, 2)
		if errors.Is(err, errTooManyValues) {
			return schemaError(kwSize, ptr)
		}
		if err != nil || n.flag != "" || !c.enum[n.canonical()] {
			return schemaError("enum", ptr)
		}
	}
	var list []json.RawMessage
	isList := strings.HasPrefix(string(bytes.TrimSpace(v)), "[") && json.Unmarshal(v, &list) == nil
	if c.pattern != nil {
		if text, ok := scalarText(v); ok {
			if !c.pattern.MatchString(text) {
				return schemaError("pattern", ptr)
			}
		}
		for i, item := range list {
			// An item that is not a scalar is refused by queryValues.
			if text, ok := scalarText(item); ok && !c.pattern.MatchString(text) {
				return schemaError("pattern", ptr+"/"+strconv.Itoa(i))
			}
		}
	}
	if c.items != nil && isList {
		for i, item := range list {
			if err := c.items.validate(item, ptr+"/"+strconv.Itoa(i)); err != nil {
				return err
			}
		}
	}
	return nil
}
