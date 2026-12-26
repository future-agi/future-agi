package models

import (
	"encoding/json"
	"regexp"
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
	raw := AnswerSchema(req.ResponseFormat)
	if raw == nil || req.TranslatedFrom == "" || req.SchemaAsBefore {
		return raw
	}
	read.uses = map[string][]string{"": nil}
	schema := ReadSchema(raw)
	if schema == nil || !read.close(schema, 0) || !read.resolved() {
		return nil
	}
	// The models after 5.5 have no such limits.
	_, version := claudeVersion(req.Model)
	if version <= 505 && (read.optional > read.mostOptional || read.unions > 16) {
		return nil
	}
	return schema.JSON()
}

// LacksAnswerSchemas reports whether a model takes no schema for its answer
// although model catalogues say so: they count a tool that is made out of the
// schema. Claude takes one from 4.5 on, and Nova none, as its cards say:
// https://docs.aws.amazon.com/bedrock/latest/userguide/model-cards.html
func LacksAnswerSchemas(model string) bool {
	if strings.Contains(model, "amazon.nova-") || strings.Contains(model, "claude-3") || strings.Contains(model, "claude-4-") {
		return true // the older names have the version before the family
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

// close closes the objects of a schema in their place, and reports whether
// Claude takes it.
func (l *claudeSchema) close(schema *Value, depth int) bool {
	if !schema.IsObject() || depth > 32 {
		return false
	}
	var object bool
	var properties, required []string
	var closed bool
	// The draft that a schema is written in says nothing about the answer.
	schema.Fields = slices.DeleteFunc(schema.Fields, func(field Member) bool { return field.Name == "$schema" })
	choice := schema.Field("anyOf") != nil || schema.Field("allOf") != nil
	for _, field := range schema.Fields {
		value := field.Value
		ok := !choice || slices.Contains(besideChoice, field.Name)
		switch field.Name {
		case "title", "description", "default":
		case "enum":
			ok = ok && value.IsList() && !slices.ContainsFunc(value.List, isNested)
		case "const":
			ok = ok && !isNested(value)
		case "type":
			kinds, several := value.Texts()
			if kind, single := value.Text(); single {
				kinds = []string{kind}
			} else {
				ok = ok && several
				l.unions++
			}
			object = slices.Contains(kinds, "object")
			ok = ok && !slices.ContainsFunc(kinds, func(kind string) bool { return !slices.Contains(jsonTypes, kind) })
		case "properties", "$defs", "definitions":
			ok = ok && value.IsObject()
			within := l.within
			for _, child := range value.Fields {
				if field.Name == "properties" {
					properties = append(properties, child.Name)
				} else if depth == 0 {
					l.within = "#/" + field.Name + "/" + child.Name
					l.uses[l.within] = nil
				}
				ok = ok && l.close(child.Value, depth+1)
			}
			l.within = within
		case "required":
			var names bool
			required, names = value.Texts()
			ok = ok && names
		case "items":
			ok = ok && l.close(value, depth+1)
		case "anyOf":
			l.unions++
			ok = ok && value.IsList()
			for _, branch := range value.List {
				ok = ok && l.close(branch, depth+1)
			}
		case "allOf":
			// One schema is how Pydantic describes a reference. Several would each have
			// to be closed, and then no object fits them all.
			ok = ok && value.IsList() && len(value.List) == 1 && l.close(value.List[0], depth+1)
		case "$ref":
			target, isText := value.Text()
			ok = ok && isText
			l.uses[l.within] = append(l.uses[l.within], target)
		case "additionalProperties":
			closed = string(value.Raw) == "false"
			ok = ok && closed
		case "minLength", "maxLength":
			ok = ok && !l.noLengths
		case "minItems":
			ok = ok && (string(value.Raw) == "0" || string(value.Raw) == "1")
		case "format":
			format, _ := value.Text()
			ok = ok && slices.Contains(claudeFormats, format)
		case "pattern":
			pattern, isText := value.Text()
			ok = ok && isText && !notInPatterns.MatchString(pattern)
		default:
			ok = false
		}
		if !ok {
			return false
		}
	}
	if object {
		// An object that names no fields may have any; closed, it would have none.
		if len(properties) == 0 {
			return false
		}
		needed := make(map[string]bool, len(required))
		for _, name := range required {
			needed[name] = true
		}
		for _, name := range properties {
			if !needed[name] {
				l.optional++
			}
		}
		if !closed {
			schema.Fields = append(schema.Fields, Member{"additionalProperties", RawValue("false")})
		}
	}
	return true
}

// besideChoice are the fields that may stand in one schema with anyOf or allOf.
var besideChoice = []string{"anyOf", "allOf", "title", "description", "default", "$defs", "definitions"}

// notInPatterns finds what Claude does not take in a pattern: looking around, a
// reference back to a group, and the edge of a word.
var notInPatterns = regexp.MustCompile(`\(\?[=!<]|\\[1-9bBk]`)

func isNested(value *Value) bool { return value.IsObject() || value.IsList() }

var jsonTypes = []string{"object", "array", "string", "integer", "number", "boolean", "null"}

var claudeFormats = []string{"date-time", "time", "date", "duration", "email", "hostname", "uri", "ipv4", "ipv6", "uuid"}
