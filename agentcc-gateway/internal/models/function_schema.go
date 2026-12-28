package models

import (
	"bytes"
	"encoding/json"
)

// FunctionSchema is the schema of a function's parameters as Claude and Amazon Bedrock
// take it. They refuse a function without one, or with an empty one, which OpenAI's and
// Google's formats allow for a function that has no parameters: it gets the schema that
// says so. A strict function has to say as well that there are no others. A schema with
// anything in it stays as it is.
func FunctionSchema(parameters json.RawMessage, strict *bool) json.RawMessage {
	given := bytes.TrimSpace(parameters)
	switch {
	case len(given) == 0, string(given) == "null":
	case given[0] == '{' && len(bytes.TrimSpace(given[1:])) == 1: // {}
	default:
		return parameters
	}
	if strict != nil && *strict {
		return json.RawMessage(`{"type":"object","properties":{},"additionalProperties":false}`)
	}
	return json.RawMessage(`{"type":"object","properties":{}}`)
}
