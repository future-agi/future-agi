package guardrails

import (
	"bytes"
	"encoding/json"
	"log/slog"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A request defines its tools and the shape of its answer beside its messages:
// each tool's name, description and parameters (a JSON schema), and the
// response format's schema. Of these only the descriptions are prose for the
// model. A name, a key or an allowed value is matched by the caller's code, so a
// check that rewrites the request rewrites descriptions and leaves the rest.

// SchemaPlace is where a string of a JSON schema is, in fixed words that hold
// nothing of the schema.
type SchemaPlace string

const (
	// SchemaDescription is the description of the schema or of a schema in it,
	// the one place whose text RewriteSchema writes.
	SchemaDescription SchemaPlace = "description"
	// SchemaName is the name of a property or of a shared schema.
	SchemaName     SchemaPlace = "name"
	SchemaEnum     SchemaPlace = "enum"
	SchemaConst    SchemaPlace = "const"
	SchemaDefault  SchemaPlace = "default"
	SchemaExamples SchemaPlace = "examples"
	SchemaOther    SchemaPlace = "other"
)

// schemaRole is what a value is by its position in a schema, whatever its key:
// a property can be called "description", and a default can hold that key.
type schemaRole uint8

const (
	schemaData   schemaRole = iota // a value the schema holds
	schemaNode                     // a schema, or a list of schemas
	schemaNamed                    // an object with a schema under each name
	schemaFormat                   // a chat response format's json_schema: a name, a description and a schema
)

// under is the role and the place of the value of key in an object of role r at
// place at.
func (r schemaRole) under(key string, at SchemaPlace) (schemaRole, SchemaPlace) {
	switch r {
	case schemaNamed:
		return schemaNode, SchemaOther
	case schemaFormat:
		switch key {
		case "schema":
			return schemaNode, SchemaOther
		case "description":
			return schemaData, SchemaDescription
		case "name":
			return schemaData, SchemaName
		}
		return schemaData, SchemaOther
	case schemaNode:
		switch key {
		case "description":
			return schemaData, SchemaDescription
		case "enum", "const", "default", "examples":
			return schemaData, SchemaPlace(key)
		case "properties", "patternProperties", "$defs", "definitions", "dependentSchemas":
			return schemaNamed, SchemaOther
		case "items", "prefixItems", "additionalItems", "unevaluatedItems", "contains",
			"additionalProperties", "unevaluatedProperties", "propertyNames",
			"anyOf", "oneOf", "allOf", "not", "if", "then", "else":
			return schemaNode, SchemaOther
		}
		return schemaData, SchemaOther
	}
	return schemaData, at
}

// RewriteSchema gives f each string of a JSON schema, keys included, in order,
// with its place, and is schema with each description as f returns it. What f
// returns for another place is not written. Every other byte is kept. It reads
// the schema in one pass; one that is not JSON is read up to where it breaks and
// returned as it is.
func RewriteSchema(schema json.RawMessage, f func(text string, at SchemaPlace) string) (rewritten json.RawMessage, changed bool) {
	return rewriteSchema(schema, schemaNode, f)
}

// RewriteResponseSchema is RewriteSchema for the json_schema of a chat response
// format, which holds the schema beside a name and a description of its own.
func RewriteResponseSchema(format json.RawMessage, f func(text string, at SchemaPlace) string) (rewritten json.RawMessage, changed bool) {
	return rewriteSchema(format, schemaFormat, f)
}

func rewriteSchema(raw json.RawMessage, role schemaRole, f func(string, SchemaPlace) string) (json.RawMessage, bool) {
	// frame is an object or a list the pass is in, and what its next value is.
	type frame struct {
		object, wantKey bool
		role, nextRole  schemaRole
		at, nextAt      SchemaPlace
	}
	s := string(raw)
	var stack []frame
	var out []byte
	last := 0
	next := func() (schemaRole, SchemaPlace) {
		if len(stack) == 0 {
			return role, SchemaOther
		}
		top := &stack[len(stack)-1]
		top.wantKey = top.object
		return top.nextRole, top.nextAt
	}
	for i := 0; i < len(s); {
		switch s[i] {
		case '{', '[':
			r, at := next()
			if at == SchemaDescription {
				at = SchemaOther // a description is a string
			}
			fr := frame{object: s[i] == '{', wantKey: s[i] == '{', role: r, at: at}
			if !fr.object {
				fr.nextAt = at
				if r == schemaNode {
					fr.nextRole = schemaNode
				}
			}
			stack = append(stack, fr)
			i++
		case '}', ']':
			if len(stack) == 0 {
				return raw, false
			}
			stack = stack[:len(stack)-1]
			i++
		case '"':
			end := stringEnd(s, i)
			if end < 0 {
				return raw, false
			}
			text, ok := decodeString(s[i:end])
			if !ok {
				return raw, false
			}
			if len(stack) > 0 && stack[len(stack)-1].wantKey {
				top := &stack[len(stack)-1]
				at := top.at
				if top.role == schemaNamed {
					at = SchemaName
				}
				f(text, at)
				top.wantKey = false
				top.nextRole, top.nextAt = top.role.under(text, top.at)
			} else if _, at := next(); at != SchemaDescription {
				f(text, at)
			} else if got := f(text, at); got != text {
				out = append(append(out, s[last:i]...), marshalText(got)...)
				last = end
			}
			i = end
		case ' ', '\t', '\n', '\r', ',', ':':
			i++
		default: // a number, true, false or null
			next()
			for i < len(s) && !strings.ContainsRune(" \t\n\r,:{}[]\"", rune(s[i])) {
				i++
			}
		}
	}
	if last == 0 {
		return raw, false
	}
	return append(out, s[last:]...), true
}

// definitions is what a request defines beside its messages. Its strings and
// bytes are shared: a check replaces them, it never writes into them.
type definitions struct {
	tools  []models.Tool
	schema json.RawMessage
}

func definitionsOf(req *models.ChatCompletionRequest) definitions {
	if req == nil {
		return definitions{}
	}
	d := definitions{tools: slices.Clone(req.Tools)}
	if req.ResponseFormat != nil {
		d.schema = req.ResponseFormat.JSONSchema
	}
	return d
}

// rewrittenIn says whether a check rewrote a description in owned, its copy of
// a request, whose definitions were d before it ran.
func (d definitions) rewrittenIn(owned *models.ChatCompletionRequest) bool {
	now := definitionsOf(owned)
	return !bytes.Equal(d.schema, now.schema) || !slices.EqualFunc(d.tools, now.tools, sameDescriptions)
}

func sameDescriptions(a, b models.Tool) bool {
	return a.Function.Description == b.Function.Description && bytes.Equal(a.Function.Parameters, b.Function.Parameters)
}

// publishDescriptions writes into req each description that a check rewrote in
// owned, its copy of req, whose definitions were before when it started. The
// copy went through JSON, so only the descriptions are taken from it and every
// other byte of req stays. req gets a new list of tools and a new response
// format: a check that outlived its timeout can still read the old ones.
func publishDescriptions(req, owned *models.ChatCompletionRequest, before definitions) {
	now := definitionsOf(owned)
	if len(req.Tools) == len(before.tools) && len(req.Tools) == len(now.tools) {
		tools := slices.Clone(req.Tools)
		for i := range tools {
			was, is, fn := before.tools[i].Function, now.tools[i].Function, &tools[i].Function
			if was.Description != is.Description {
				fn.Description = is.Description
			}
			if !bytes.Equal(was.Parameters, is.Parameters) {
				fn.Parameters = copyDescriptions(RewriteSchema, fn.Parameters, was.Parameters, is.Parameters)
			}
		}
		req.Tools = tools
	}
	if req.ResponseFormat != nil && !bytes.Equal(before.schema, now.schema) {
		format := *req.ResponseFormat
		format.JSONSchema = copyDescriptions(RewriteResponseSchema, format.JSONSchema, before.schema, now.schema)
		req.ResponseFormat = &format
	}
}

// copyDescriptions is schema with each description that differs between was and
// is, two versions of the same schema, as is has it. The descriptions are
// matched by their order.
func copyDescriptions(rewrite schemaRewriter, schema, was, is json.RawMessage) json.RawMessage {
	old, rewritten, n := schemaDescriptions(rewrite, was), schemaDescriptions(rewrite, is), -1
	out, _ := rewrite(schema, func(text string, at SchemaPlace) string {
		if at != SchemaDescription {
			return text
		}
		if n++; n < len(old) && n < len(rewritten) && old[n] != rewritten[n] {
			return rewritten[n]
		}
		return text
	})
	return out
}

// schemaRewriter is RewriteSchema or RewriteResponseSchema.
type schemaRewriter func(json.RawMessage, func(string, SchemaPlace) string) (json.RawMessage, bool)

// schemaDescriptions is the descriptions in raw, in order.
func schemaDescriptions(rewrite schemaRewriter, raw json.RawMessage) (texts []string) {
	rewrite(raw, func(text string, at SchemaPlace) string {
		if at == SchemaDescription {
			texts = append(texts, text)
		}
		return text
	})
	return texts
}

// changedDescriptions is each description that differs between was and is, two
// versions of the same tools, without the words around the difference: they are
// in both as often, and need no count.
func changedDescriptions(was, is []models.ToolFunction) (before, after []string) {
	add := func(old, now string) {
		if old != now {
			old, now = withoutCommonWords(old, now)
			before, after = append(before, old), append(after, now)
		}
	}
	for i := range was {
		add(was[i].Description, is[i].Description)
		if !bytes.Equal(was[i].Parameters, is[i].Parameters) {
			old, now := schemaDescriptions(RewriteSchema, was[i].Parameters), schemaDescriptions(RewriteSchema, is[i].Parameters)
			for k := range min(len(old), len(now)) {
				add(old[k], now[k])
			}
		}
	}
	return before, after
}

// withoutCommonWords is a and b without the words that both start with and the
// words that both end with. A text that is JSON stays, since its strings are
// counted, and what is left of another starts with a point, so that it is none.
func withoutCommonWords(a, b string) (string, string) {
	for _, text := range []string{a, b} {
		if json.Valid([]byte(text)) {
			return a, b
		}
	}
	n := 0
	for n < len(a) && n < len(b) && a[n] == b[n] {
		n++
	}
	start := max(strings.LastIndexFunc(a[:n], betweenWords), 0)
	a, b = a[start:], b[start:]
	n = 0
	for n < len(a) && n < len(b) && a[len(a)-1-n] == b[len(b)-1-n] {
		n++
	}
	if end := strings.IndexFunc(a[len(a)-n:], betweenWords); end >= 0 {
		a, b = a[:len(a)-n+end], b[:len(b)-n+end]
	}
	return "." + a, "." + b
}

// unreadMessage is what the record of a check says when its time ran out before
// it had read every place outside the messages (CheckResult.Unread).
const unreadMessage = "the tools and other fields were not read completely"

// recordedResult is what the result cr of the check name is recorded as, and the
// action it is recorded with: what was found in the messages and outside them
// (CheckResult.Places), each when its own score is over the threshold. Under
// redact, matches outside the messages that cannot be rewritten refuse the
// request (CheckResult.Unwritten); under block, secret-detection reports a
// secret outside the messages that would be sent unchanged as a match in cr,
// while any other match outside the messages is recorded as logged. A check
// that did not read every place is recorded whatever it found, and the
// gateway's own log has a warning.
func recordedResult(name string, cr *CheckResult, action Action, threshold float64) (*CheckResult, Action) {
	if cr == nil || cr.Err != nil || cr.Places == nil && !cr.Unread {
		return cr, action
	}
	if cr.Unread {
		logDiagnostic(nil, slog.LevelWarn, "guardrail did not read the tools and other fields of a request completely", "guardrail", name)
	}
	inMessages, inPlaces := shouldTrigger(cr, threshold), shouldTrigger(cr.Places, threshold)
	found := *cr
	switch {
	case inMessages && action == ActionBlock:
		return cr, action
	case inMessages && inPlaces:
		found.Message = strings.TrimSuffix(cr.Message, passThroughNote) + "; " + cr.Places.Message
	case inPlaces:
		found = *cr.Places
	case !inMessages && cr.Unread:
		// With no score it is over every threshold (shouldTrigger).
		return &CheckResult{Message: unreadMessage}, ActionLog
	case !inMessages:
		return cr, action
	}
	if action == ActionBlock {
		action = ActionLog
	}
	if cr.Unread {
		found.Message += "; " + unreadMessage
	}
	return &found, action
}
