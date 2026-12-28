package common

import (
	"bytes"
	"encoding/json"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// CallInputs knows which tool calls of an answer have no arguments. A stream of Claude or
// Bedrock has no piece for them then, and Cohere can write an empty text. A chat client
// reads the arguments as JSON and cannot read that. The zero value has seen no call.
type CallInputs struct {
	sent  []bool
	whole map[int]string // arguments that came with the start of a call
}

// Begins is told that the next call begins, and Reads the piece of arguments of a call.
func (c *CallInputs) Begins() { c.sent = append(c.sent, false) }

// BeginsWith is Begins for a start that can hold all the arguments. Claude's holds {}, and
// the pieces follow; a server that speaks its format can put them there and send no piece.
func (c *CallInputs) BeginsWith(input json.RawMessage) {
	c.Begins()
	var fields map[string]json.RawMessage
	if json.Unmarshal(input, &fields) != nil || len(fields) == 0 {
		return
	}
	if c.whole == nil {
		c.whole = make(map[int]string)
	}
	c.whole[len(c.sent)-1] = string(bytes.TrimSpace(input))
}

func (c *CallInputs) Reads(index int, piece string) {
	if piece != "" && index >= 0 && index < len(c.sent) {
		c.sent[index] = true
	}
}

// Empty is the arguments for each call that had no piece, for the piece that ends the
// answer with finish: those of its start, else {}. When the answer did not end by itself,
// those of its last call can be what is missing, and it stays as it is.
func (c *CallInputs) Empty(finish string) []models.ToolCallDelta {
	var calls []models.ToolCallDelta
	for i, sent := range c.sent {
		arguments, whole := c.whole[i]
		if sent || !whole && i == len(c.sent)-1 && finish != "tool_calls" && finish != "stop" {
			continue
		}
		if !whole {
			arguments = "{}"
		}
		calls = append(calls, models.ToolCallDelta{Index: i, Function: &models.FunctionCallDelta{Arguments: arguments}})
	}
	c.sent, c.whole = nil, nil
	return calls
}
