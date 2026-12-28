package anthropic

import (
	"encoding/json"
	"errors"
	"io"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// toolUseBlocks is the calls of an answer as tool_use blocks, and whether one of them was
// cut off. names has the tools whose name was shortened for the provider.
func toolUseBlocks(calls []models.ToolCall, names map[string]string, finishReason string) (blocks []ContentBlock, cut bool) {
	for _, call := range calls {
		name := call.Function.Name
		if original, ok := names[name]; ok {
			name = original
		}
		input, unfinished := toolInput(call.Function.Arguments, finishReason)
		cut = cut || unfinished
		blocks = append(blocks, ContentBlock{Type: "tool_use", ID: call.ID, Name: name, Input: input})
	}
	return blocks, cut
}

// toolInput is the input of a tool_use block for the arguments of a call. An answer that
// ends at its length limit in the middle of a call has unfinished arguments: the block has
// the parameters that came whole, without the one that was cut, as in Anthropic's own
// answers. Arguments that are no JSON in an answer that was not cut stay what they are.
func toolInput(arguments, finishReason string) (input json.RawMessage, cut bool) {
	arguments = strings.TrimSpace(arguments)
	if arguments == "" || arguments == "null" {
		return json.RawMessage(`{}`), false
	}
	if json.Valid([]byte(arguments)) {
		return json.RawMessage(arguments), false
	}
	whole, unfinished := wholeParameters(arguments)
	if !unfinished && finishReason != "length" {
		return json.RawMessage(arguments), false
	}
	return json.RawMessage(whole), true
}

// wholeParameters is the object that arguments begins, with each parameter that came whole.
// unfinished says that arguments ends where the object goes on.
func wholeParameters(arguments string) (object string, unfinished bool) {
	d := json.NewDecoder(strings.NewReader(arguments))
	if brace, err := d.Token(); err != nil || brace != json.Delim('{') {
		return `{}`, false
	}
	for end := d.InputOffset(); ; end = d.InputOffset() {
		var value json.RawMessage
		name, err := d.Token()
		if err == nil && name == json.Delim('}') {
			return arguments[:end] + `}`, false // something stands behind the object
		}
		if err == nil {
			err = d.Decode(&value)
		}
		if err == nil && d.InputOffset() == int64(len(arguments)) && strings.IndexByte("0123456789", value[len(value)-1]) >= 0 {
			err = io.ErrUnexpectedEOF // a number can go on
		}
		if err != nil {
			return arguments[:end] + `}`, errors.Is(err, io.EOF) || errors.Is(err, io.ErrUnexpectedEOF)
		}
	}
}

// stopReasonOf is the stop_reason for a finish_reason. An answer with a call that was cut off
// says max_tokens, also when the provider said something else: a client that looks at it can
// tell that the call is not whole. Not every client looks.
func stopReasonOf(finishReason string, cut bool) string {
	reason := reverseMapFinishReason(finishReason)
	if cut && reason != "refusal" {
		return "max_tokens"
	}
	return reason
}
