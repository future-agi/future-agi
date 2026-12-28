package common

import "github.com/futureagi/agentcc-gateway/internal/models"

// CallInputs knows which tool calls of an answer have no arguments. A stream of Claude or
// Bedrock has no piece for them then, and Cohere can write an empty text. A chat client
// reads the arguments as JSON and cannot read that. The zero value has seen no call.
type CallInputs struct{ sent []bool }

// Begins is told that the next call begins, and Reads the piece of arguments of a call.
func (c *CallInputs) Begins() { c.sent = append(c.sent, false) }

func (c *CallInputs) Reads(index int, piece string) {
	if piece != "" && index >= 0 && index < len(c.sent) {
		c.sent[index] = true
	}
}

// Empty is the arguments {} for each call that had none, for the piece that ends the
// answer with finish. When the answer did not end by itself, those of its last call can
// be what is missing, and it stays as it is.
func (c *CallInputs) Empty(finish string) []models.ToolCallDelta {
	var calls []models.ToolCallDelta
	for i, sent := range c.sent {
		if sent || i == len(c.sent)-1 && finish != "tool_calls" && finish != "stop" {
			continue
		}
		calls = append(calls, models.ToolCallDelta{Index: i, Function: &models.FunctionCallDelta{Arguments: "{}"}})
	}
	c.sent = nil
	return calls
}
