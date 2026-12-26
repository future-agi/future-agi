package models

import (
	"encoding/json"
	"slices"
	"strings"
)

// CohereAnswerSchema is the schema that a json_schema response format is sent
// to Cohere with, or nil when Cohere would refuse the request for it and gets
// plain JSON mode instead. Cohere takes a schema without tools only, with an
// object at the top, at least one required field in every object, and no limits
// on numbers, lengths or lists:
// https://docs.cohere.com/docs/structured-outputs-json#unsupported-schema-features
// https://docs.cohere.com/reference/chat (response_format)
func CohereAnswerSchema(req *ChatCompletionRequest) json.RawMessage {
	if req == nil || req.SchemaAsBefore || req.ResponseFormat == nil || req.ResponseFormat.Type != "json_schema" || len(req.Tools) > 0 {
		return nil
	}
	raw := AnswerSchema(req.ResponseFormat)
	schema := ReadSchema(raw)
	if schema == nil || !isObjectSchema(schema) || !cohereTakesSchema(schema) {
		return nil
	}
	return raw
}

func isObjectSchema(schema *Value) bool {
	kind := schema.Field("type")
	return kind != nil && string(kind.Raw) == `"object"`
}

func cohereTakesSchema(node *Value) bool {
	if !node.IsObject() {
		return false
	}
	refused := func(schema *Value) bool { return !cohereTakesSchema(schema) }
	for _, field := range node.Fields {
		value := field.Value
		switch field.Name {
		case "title", "description", "default", "examples", "enum", "const", "required", "$ref", "$schema", "$id":
		case "type":
			if _, single := value.Text(); !single {
				return false
			}
		case "properties", "$defs", "definitions":
			if !value.IsObject() || slices.ContainsFunc(value.Fields, func(child Member) bool { return refused(child.Value) }) {
				return false
			}
		case "items":
			if refused(value) {
				return false
			}
		case "additionalProperties":
			if raw := string(value.Raw); raw != "true" && raw != "false" && refused(value) {
				return false
			}
		case "anyOf":
			if !value.IsList() || slices.ContainsFunc(value.List, refused) {
				return false
			}
		case "format":
			switch format, _ := value.Text(); format {
			case "date-time", "uuid", "date", "time":
			default:
				return false
			}
		case "pattern":
			pattern, ok := value.Text()
			if !ok || strings.ContainsAny(pattern, "^$") || strings.Contains(pattern, "?=") || strings.Contains(pattern, "?!") {
				return false
			}
		default:
			return false
		}
	}
	required := node.Field("required")
	return !isObjectSchema(node) || required != nil && len(required.List) > 0
}
