package requestview

import "github.com/futureagi/agentcc-gateway/internal/models"

// The fields that a view reads as text, or by which it finds the text, in a
// body that is sent as the client wrote it. responsesShape also has the fields
// that decide how the call runs and what it is counted under.
var (
	partShape = &models.KeyShape{
		Fields: []string{
			"type", "text", "refusal", "title", "output", "content", "stdout", "stderr", "logs", "lines", "image_url",
		},
		In: map[string]*models.KeyShape{"image_url": {Fields: []string{"url"}}},
	}
	toolShape = &models.KeyShape{
		Fields: []string{"type", "name", "description", "server_label", "function"},
		In:     map[string]*models.KeyShape{"function": {Fields: []string{"name", "description"}}},
	}

	responsesShape = &models.KeyShape{
		OnlyFields: true,
		Fields:     []string{"instructions", "input", "prompt", "tools", "stream", "background", "metadata", "session_id"},
		In: map[string]*models.KeyShape{
			"tools": toolShape,
			"prompt": {
				Fields: []string{"variables"},
				In:     map[string]*models.KeyShape{"variables": {Each: partShape}},
			},
			"input": {
				Fields: []string{
					"type", "role", "name", "content", "output", "outputs", "error", "input", "arguments", "code",
					"action", "operation", "text", "title", "stdout", "stderr", "logs", "lines",
				},
				In: map[string]*models.KeyShape{"content": partShape, "output": partShape, "outputs": partShape},
			},
		},
	}

	threadMessageShape = &models.KeyShape{
		Fields: []string{"role", "content"},
		In:     map[string]*models.KeyShape{"content": partShape},
	}
	// assistantsShape is every body of the Assistants and Vector Stores APIs:
	// a field has the same meaning in each body that has it.
	assistantsShape = &models.KeyShape{
		OnlyFields: true,
		Fields: []string{
			"instructions", "additional_instructions", "messages", "additional_messages", "thread", "tool_outputs",
			"role", "content", "query", "tools",
		},
		In: map[string]*models.KeyShape{
			"messages":            threadMessageShape,
			"additional_messages": threadMessageShape,
			"thread": {
				Fields: []string{"messages"},
				In:     map[string]*models.KeyShape{"messages": threadMessageShape},
			},
			"tool_outputs": {Fields: []string{"tool_call_id", "output"}},
			"content":      partShape,
			"tools":        toolShape,
		},
	}
)

// ResponsesOneKey is body, a Responses API body that is valid JSON, with each
// field of responsesShape written once, and no key repeated in its value
// (models.OneKeyPerField). The body's other fields stay as they came.
func ResponsesOneKey(body []byte) []byte { return models.OneKeyPerField(body, responsesShape) }

// AssistantsOneKey is ResponsesOneKey for a body of the Assistants or Vector
// Stores API.
func AssistantsOneKey(body []byte) []byte { return models.OneKeyPerField(body, assistantsShape) }
