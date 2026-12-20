package restmcp

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
)

// A tool whose inputSchema root carries x-graphqlOperation runs GraphQL
// documents of that one operation type, "query" or "mutation". The vendor
// reads the document, so the runtime reads it first, with a lexer and the
// top-level structure of the GraphQL grammar (never a substring search, which
// a comment, a string or a field named "mutation" would fool), and refuses a
// document of another type before any request is made.

// keyGraphQL is the inputSchema annotation that names the operation type.
const keyGraphQL = "x-graphqlOperation"

type gqlKind int

const (
	gqlName gqlKind = iota
	gqlPunct
	gqlValue // a number or a string
)

type gqlToken struct {
	kind gqlKind
	text string
}

// lexGraphQL splits a document into tokens. Whitespace, commas, the byte
// order mark and comments are ignored; strings and block strings are single
// tokens, so nothing inside them is read as syntax.
func lexGraphQL(doc string) ([]gqlToken, error) {
	var toks []gqlToken
	rs := []rune(doc)
	for i := 0; i < len(rs); {
		c := rs[i]
		switch {
		case c == ' ' || c == '\t' || c == '\n' || c == '\r' || c == ',' || c == '\ufeff':
			i++
		case c == '#':
			for i < len(rs) && rs[i] != '\n' && rs[i] != '\r' {
				i++
			}
		case c == '"':
			end, err := gqlStringEnd(rs, i)
			if err != nil {
				return nil, err
			}
			toks = append(toks, gqlToken{gqlValue, "\"\""})
			i = end
		case c == '_' || (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z'):
			j := i + 1
			for j < len(rs) && (rs[j] == '_' || (rs[j] >= 'a' && rs[j] <= 'z') || (rs[j] >= 'A' && rs[j] <= 'Z') || (rs[j] >= '0' && rs[j] <= '9')) {
				j++
			}
			toks = append(toks, gqlToken{gqlName, string(rs[i:j])})
			i = j
		case c == '-' || (c >= '0' && c <= '9'):
			j := i + 1
			for j < len(rs) && (rs[j] == '.' || rs[j] == '+' || rs[j] == '-' || rs[j] == '_' || (rs[j] >= '0' && rs[j] <= '9') || (rs[j] >= 'a' && rs[j] <= 'z') || (rs[j] >= 'A' && rs[j] <= 'Z')) {
				j++
			}
			toks = append(toks, gqlToken{gqlValue, "0"})
			i = j
		case c == '.':
			if i+2 < len(rs) && rs[i+1] == '.' && rs[i+2] == '.' {
				toks = append(toks, gqlToken{gqlPunct, "..."})
				i += 3
			} else {
				return nil, errors.New("has a stray '.'")
			}
		case c == '!' || c == '$' || c == '&' || c == '(' || c == ')' || c == ':' || c == '=' || c == '@' ||
			c == '[' || c == ']' || c == '{' || c == '|' || c == '}':
			toks = append(toks, gqlToken{gqlPunct, string(c)})
			i++
		default:
			return nil, errors.New("has a character GraphQL does not use")
		}
	}
	return toks, nil
}

// gqlStringEnd is the index just after the string or block string that starts
// at rs[start].
func gqlStringEnd(rs []rune, start int) (int, error) {
	if start+2 < len(rs) && rs[start+1] == '"' && rs[start+2] == '"' {
		for i := start + 3; i < len(rs); i++ {
			switch {
			case rs[i] == '\\' && i+3 < len(rs) && rs[i+1] == '"' && rs[i+2] == '"' && rs[i+3] == '"':
				i += 3
			case rs[i] == '"' && i+2 < len(rs) && rs[i+1] == '"' && rs[i+2] == '"':
				return i + 3, nil
			}
		}
		return 0, errors.New("has a block string that is not closed")
	}
	for i := start + 1; i < len(rs); i++ {
		switch rs[i] {
		case '\\':
			i++
		case '"':
			return i + 1, nil
		case '\n', '\r':
			return 0, errors.New("has a string that is not closed")
		}
	}
	return 0, errors.New("has a string that is not closed")
}

var closerOf = map[string]string{"{": "}", "(": ")", "[": "]"}

// skipGroup returns the index after the bracket group that opens at toks[i],
// with its nested groups held to match.
func skipGroup(toks []gqlToken, i int) (int, error) {
	var stack []string
	for ; i < len(toks); i++ {
		t := toks[i]
		if t.kind != gqlPunct {
			continue
		}
		if c, open := closerOf[t.text]; open {
			stack = append(stack, c)
			continue
		}
		if t.text == "}" || t.text == ")" || t.text == "]" {
			if len(stack) == 0 || stack[len(stack)-1] != t.text {
				return 0, errors.New("has brackets that do not match")
			}
			stack = stack[:len(stack)-1]
			if len(stack) == 0 {
				return i + 1, nil
			}
		}
	}
	return 0, errors.New("has brackets that are not closed")
}

// skipHeaderAndSelection steps over what follows an operation or fragment
// keyword up to and including its selection set: names, directives and
// variable definitions, then the braces.
func skipHeaderAndSelection(toks []gqlToken, i int) (int, error) {
	for i < len(toks) {
		t := toks[i]
		switch {
		case t.kind == gqlName || (t.kind == gqlPunct && t.text == "@"):
			i++
		case t.kind == gqlPunct && t.text == "(":
			next, err := skipGroup(toks, i)
			if err != nil {
				return 0, err
			}
			i = next
		case t.kind == gqlPunct && t.text == "{":
			return skipGroup(toks, i)
		default:
			return 0, errors.New("is not an executable GraphQL document")
		}
	}
	return 0, errors.New("has an operation with no selection set")
}

// graphQLOperationTypes lists the operation type of every operation in doc,
// in order. A document that is not an executable GraphQL document (anything
// at its top level but operations and fragments, brackets that do not match,
// no operation at all) is an error, and is refused like any other mismatch.
func graphQLOperationTypes(doc string) ([]string, error) {
	toks, err := lexGraphQL(doc)
	if err != nil {
		return nil, err
	}
	var ops []string
	for i := 0; i < len(toks); {
		t := toks[i]
		switch {
		case t.kind == gqlPunct && t.text == "{":
			next, err := skipGroup(toks, i)
			if err != nil {
				return nil, err
			}
			ops, i = append(ops, "query"), next
		case t.kind == gqlName && (t.text == "query" || t.text == "mutation" || t.text == "subscription"):
			next, err := skipHeaderAndSelection(toks, i+1)
			if err != nil {
				return nil, err
			}
			ops, i = append(ops, t.text), next
		case t.kind == gqlName && t.text == "fragment":
			next, err := skipHeaderAndSelection(toks, i+1)
			if err != nil {
				return nil, err
			}
			i = next
		default:
			return nil, errors.New("is not an executable GraphQL document")
		}
	}
	if len(ops) == 0 {
		return nil, errors.New("has no operation")
	}
	return ops, nil
}

// graphQLBody checks a GraphQL tool's body and returns the bytes to send. The
// body is read once and written again from what was read: the vendor sees
// exactly the document that was checked. Only query and variables are sent; a
// key given twice, another key (operationName, extensions), a query that is
// not a string or variables that are not an object are refused, because a
// vendor could read them differently from the runtime.
func graphQLBody(body json.RawMessage, kind string) ([]byte, error) {
	dec := json.NewDecoder(bytes.NewReader(body))
	if tok, err := dec.Token(); err != nil || tok != json.Delim('{') {
		return nil, argErrorf("argument %q must be an object with a query", bodyInput)
	}
	var query string
	var variables json.RawMessage
	seen := map[string]bool{}
	for dec.More() {
		keyTok, err := dec.Token()
		if err != nil {
			return nil, argErrorf("argument %q is not valid JSON", bodyInput)
		}
		key, _ := keyTok.(string)
		if seen[key] {
			// Neither the key nor its value is repeated: both are the caller's.
			return nil, argErrorf("argument %q gives a key twice", bodyInput)
		}
		seen[key] = true
		var raw json.RawMessage
		if err := dec.Decode(&raw); err != nil {
			return nil, argErrorf("argument %q is not valid JSON", bodyInput)
		}
		switch key {
		case "query":
			if err := json.Unmarshal(raw, &query); err != nil {
				return nil, argErrorf("body.query must be a string holding one GraphQL document")
			}
		case "variables":
			trimmed := bytes.TrimSpace(raw)
			if bytes.Equal(trimmed, []byte("null")) {
				continue
			}
			var obj map[string]json.RawMessage
			if err := json.Unmarshal(trimmed, &obj); err != nil || obj == nil {
				return nil, argErrorf("body.variables must be an object")
			}
			variables = trimmed
		default:
			return nil, argErrorf("body takes query and variables only")
		}
	}
	if _, err := dec.Token(); err != nil && !errors.Is(err, io.EOF) {
		return nil, argErrorf("argument %q is not valid JSON", bodyInput)
	}
	if !seen["query"] {
		return nil, argErrorf("body.query is required")
	}
	ops, err := graphQLOperationTypes(query)
	if err != nil {
		return nil, argErrorf("body.query %s", err)
	}
	for _, op := range ops {
		if op != kind {
			return nil, argErrorf("this tool runs GraphQL %s documents only, and body.query holds a %s operation", kind, op)
		}
	}
	out := map[string]any{"query": query}
	if variables != nil {
		out["variables"] = variables
	}
	b, err := json.Marshal(out)
	if err != nil {
		return nil, argErrorf("argument %q cannot be sent", bodyInput)
	}
	return b, nil
}
