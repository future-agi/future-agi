package models

import (
	"encoding/json"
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
	if req == nil || req.ResponseFormat == nil || req.ResponseFormat.Type != "json_schema" || len(req.Tools) > 0 {
		return nil
	}
	schema := req.ResponseFormat.JSONSchema
	var wrapper struct {
		Schema json.RawMessage `json:"schema"`
	}
	if json.Unmarshal(schema, &wrapper) == nil && len(wrapper.Schema) > 0 {
		schema = wrapper.Schema
	}
	var root map[string]any
	if json.Unmarshal(schema, &root) != nil || root["type"] != "object" || !cohereTakesSchema(root) {
		return nil
	}
	return schema
}

func cohereTakesSchema(value any) bool {
	node, ok := value.(map[string]any)
	if !ok {
		return false
	}
	for key, v := range node {
		switch key {
		case "title", "description", "default", "examples", "enum", "const", "required", "$ref", "$schema", "$id":
		case "type":
			if _, single := v.(string); !single {
				return false
			}
		case "properties", "$defs", "definitions":
			children, ok := v.(map[string]any)
			if !ok {
				return false
			}
			for _, child := range children {
				if !cohereTakesSchema(child) {
					return false
				}
			}
		case "items":
			if !cohereTakesSchema(v) {
				return false
			}
		case "additionalProperties":
			if _, boolean := v.(bool); !boolean && !cohereTakesSchema(v) {
				return false
			}
		case "anyOf":
			branches, ok := v.([]any)
			if !ok {
				return false
			}
			for _, branch := range branches {
				if !cohereTakesSchema(branch) {
					return false
				}
			}
		case "format":
			switch v {
			case "date-time", "uuid", "date", "time":
			default:
				return false
			}
		case "pattern":
			pattern, ok := v.(string)
			if !ok || strings.ContainsAny(pattern, "^$") || strings.Contains(pattern, "?=") || strings.Contains(pattern, "?!") {
				return false
			}
		default:
			return false
		}
	}
	if node["type"] == "object" {
		required, _ := node["required"].([]any)
		return len(required) > 0
	}
	return true
}
