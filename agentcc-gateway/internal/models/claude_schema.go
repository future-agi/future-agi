package models

import (
	"encoding/json"
	"slices"
	"strings"
)

// AnswerSchema is the schema in a json_schema response format, with or without
// OpenAI's wrapper around it, and nil in any other.
func AnswerSchema(rf *ResponseFormat) json.RawMessage {
	if rf == nil || rf.Type != "json_schema" || len(rf.JSONSchema) == 0 {
		return nil
	}
	var wrapper struct {
		Schema json.RawMessage `json:"schema"`
	}
	if json.Unmarshal(rf.JSONSchema, &wrapper) == nil && len(wrapper.Schema) > 0 {
		return wrapper.Schema
	}
	return rf.JSONSchema
}

// ClaudeAnswerSchema is the schema that a request's response format is sent to
// Claude with. A chat client's own goes on as it was sent. One that the gateway
// translated from another API was written by other rules, and Claude would
// refuse the whole request for it: its objects are closed, as Claude wants them,
// and nil is the answer for one with something that Claude does not take.
// https://platform.claude.com/docs/en/build-with-claude/structured-outputs/schema-rules
func ClaudeAnswerSchema(req *ChatCompletionRequest) json.RawMessage {
	return claudeAnswerSchema(req, claudeSchema{mostOptional: 24})
}

// BedrockAnswerSchema is ClaudeAnswerSchema for a model on Bedrock, Claude or
// not. It takes half as many optional fields, and no limit on a text's length,
// which Anthropic accepts and does not enforce:
// https://docs.aws.amazon.com/bedrock/latest/userguide/structured-output.html
func BedrockAnswerSchema(req *ChatCompletionRequest) json.RawMessage {
	return claudeAnswerSchema(req, claudeSchema{mostOptional: 12, noLengths: true})
}

func claudeAnswerSchema(req *ChatCompletionRequest, read claudeSchema) json.RawMessage {
	if req == nil {
		return nil
	}
	schema := AnswerSchema(req.ResponseFormat)
	if schema == nil || req.TranslatedFrom == "" {
		return schema
	}
	read.uses = map[string][]string{"": nil}
	closed, ok := read.read(schema, 0)
	if !ok || !read.resolved() {
		return nil
	}
	// The models after 5.5 have no such limits.
	_, version := claudeVersion(req.Model)
	if version <= 505 && (read.optional > read.mostOptional || read.unions > 16) {
		return nil
	}
	return closed
}

// LacksAnswerSchemas reports whether a model takes no schema for its answer
// although model catalogues say so: they count a tool that is made out of the
// schema. Claude takes one from 4.5 on, and Nova none, as its cards say:
// https://docs.aws.amazon.com/bedrock/latest/userguide/model-cards.html
func LacksAnswerSchemas(model string) bool {
	if strings.Contains(model, "amazon.nova-") || strings.Contains(model, "claude-3") {
		return true
	}
	family, version := claudeVersion(model)
	return (family == "opus" || family == "sonnet" || family == "haiku") && version < 405
}

// claudeSchema is what one reading of a schema finds: how many fields are
// optional, how many are choices, and which definitions the schema itself ("")
// and each definition use.
type claudeSchema struct {
	mostOptional     int
	noLengths        bool
	optional, unions int
	uses             map[string][]string
	within           string
}

// resolved reports whether every reference leads to a definition, and none back
// to where it came from.
func (l *claudeSchema) resolved() bool {
	done := make(map[string]bool, len(l.uses))
	var follow func(string) bool
	follow = func(name string) bool {
		if finished, begun := done[name]; begun {
			return finished
		}
		uses, defined := l.uses[name]
		done[name] = false
		for _, next := range uses {
			if !follow(next) {
				return false
			}
		}
		done[name] = defined
		return defined
	}
	for name := range l.uses {
		if !follow(name) {
			return false
		}
	}
	return true
}

func (l *claudeSchema) read(raw json.RawMessage, depth int) (json.RawMessage, bool) {
	fields, isObject := ObjectMembers(raw)
	if !isObject || depth > 32 {
		return nil, false
	}
	var kind string
	var properties, required []string
	var closed bool
	// The draft that a schema is written in says nothing about the answer.
	fields = slices.DeleteFunc(fields, func(field Member) bool { return field.Name == "$schema" })
	choice := slices.ContainsFunc(fields, func(field Member) bool { return field.Name == "anyOf" })
	for i := range fields {
		field := &fields[i]
		ok := true
		switch field.Name {
		case "title", "description", "default":
		case "enum":
			var values []any
			ok = json.Unmarshal(field.Value, &values) == nil && !slices.ContainsFunc(values, isNested)
		case "const":
			var value any
			ok = json.Unmarshal(field.Value, &value) == nil && !isNested(value)
		case "type":
			var kinds []string
			if json.Unmarshal(field.Value, &kind) != nil {
				ok = json.Unmarshal(field.Value, &kinds) == nil
				l.unions++
			}
		case "properties", "$defs", "definitions":
			var children []Member
			if children, ok = ObjectMembers(field.Value); !ok {
				break
			}
			within := l.within
			for j := range children {
				if field.Name == "properties" {
					properties = append(properties, children[j].Name)
				} else if depth == 0 {
					l.within = "#/" + field.Name + "/" + children[j].Name
					l.uses[l.within] = nil
				}
				if children[j].Value, ok = l.read(children[j].Value, depth+1); !ok {
					return nil, false
				}
			}
			l.within = within
			field.Value = JoinMembers(children)
		case "required":
			ok = json.Unmarshal(field.Value, &required) == nil
		case "items":
			field.Value, ok = l.read(field.Value, depth+1)
		case "anyOf":
			l.unions++
			var branches []json.RawMessage
			if ok = json.Unmarshal(field.Value, &branches) == nil; !ok {
				break
			}
			for j := range branches {
				if branches[j], ok = l.read(branches[j], depth+1); !ok {
					return nil, false
				}
			}
			field.Value, _ = json.Marshal(branches)
		case "$ref":
			var target string
			ok = json.Unmarshal(field.Value, &target) == nil
			l.uses[l.within] = append(l.uses[l.within], target)
		case "additionalProperties":
			closed = string(field.Value) == "false"
			ok = closed
		case "minLength", "maxLength":
			ok = !l.noLengths
		case "minItems":
			ok = string(field.Value) == "0" || string(field.Value) == "1"
		case "format":
			var format string
			ok = json.Unmarshal(field.Value, &format) == nil && slices.Contains(claudeFormats, format)
		default:
			ok = false
		}
		if !ok || choice && !slices.Contains(besideChoice, field.Name) {
			return nil, false
		}
	}
	if kind == "object" {
		// An object that names no fields may have any; closed, it would have none.
		if len(properties) == 0 {
			return nil, false
		}
		for _, name := range properties {
			if !slices.Contains(required, name) {
				l.optional++
			}
		}
		if !closed {
			fields = append(fields, Member{"additionalProperties", json.RawMessage("false")})
		}
	}
	return JoinMembers(fields), true
}

// besideChoice are the fields that may stand in one schema with anyOf.
var besideChoice = []string{"anyOf", "title", "description", "default", "$defs", "definitions"}

func isNested(value any) bool {
	switch value.(type) {
	case map[string]any, []any:
		return true
	}
	return false
}

var claudeFormats = []string{"date-time", "time", "date", "duration", "email", "hostname", "uri", "ipv4", "ipv6", "uuid"}
