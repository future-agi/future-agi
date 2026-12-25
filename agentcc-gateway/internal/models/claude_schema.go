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
	if req == nil {
		return nil
	}
	schema := AnswerSchema(req.ResponseFormat)
	if schema == nil || req.TranslatedFrom == "" {
		return schema
	}
	var limits claudeLimits
	closed, ok := limits.read(schema, 0)
	if !ok || limits.optional > 24 || limits.unions > 16 {
		return nil
	}
	return closed
}

type claudeLimits struct{ optional, unions int }

func (l *claudeLimits) read(raw json.RawMessage, depth int) (json.RawMessage, bool) {
	fields, isObject := ObjectMembers(raw)
	if !isObject || depth > 32 {
		return nil, false
	}
	var kind string
	var properties, required []string
	var closed bool
	for i := range fields {
		field := &fields[i]
		ok := true
		switch field.Name {
		case "title", "description", "enum", "const", "default":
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
			for j := range children {
				if field.Name == "properties" {
					properties = append(properties, children[j].Name)
				}
				if children[j].Value, ok = l.read(children[j].Value, depth+1); !ok {
					return nil, false
				}
			}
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
			ok = json.Unmarshal(field.Value, &target) == nil && strings.HasPrefix(target, "#/")
		case "additionalProperties":
			closed = string(field.Value) == "false"
			ok = closed
		case "minItems":
			ok = string(field.Value) == "0" || string(field.Value) == "1"
		case "format":
			var format string
			ok = json.Unmarshal(field.Value, &format) == nil && slices.Contains(claudeFormats, format)
		default:
			ok = false
		}
		if !ok {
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

var claudeFormats = []string{"date-time", "time", "date", "duration", "email", "hostname", "uri", "ipv4", "ipv6", "uuid"}
