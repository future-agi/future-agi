package anthropic

import (
	"context"
	"encoding/json"
	"fmt"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/translation"
)

const maxPendingToolBytes = 64 * 1024
const maxStreamTools = 128

type streamTool struct {
	id, name, arguments string
	block               int
	started, stopped    bool
	read                translation.CallArguments // of all its arguments
}

// Tool index, not the most recently emitted block, owns each argument delta.
// Hold only incomplete protocol state until id/name/arguments are available.
func toolDelta(ctx context.Context, state *streamState, tc models.ToolCallDelta, events chan<- []byte) error {
	if tc.Index < 0 {
		return fmt.Errorf("negative tool index")
	}
	if tc.Custom {
		return errCustomCall()
	}
	if state.tools == nil {
		state.tools = make(map[int]*streamTool)
	}
	tool := state.tools[tc.Index]
	if tool == nil {
		if len(state.tools) >= maxStreamTools {
			return fmt.Errorf("too many streaming tools")
		}
		tool = &streamTool{}
		state.tools[tc.Index] = tool
		state.toolOrder = append(state.toolOrder, tc.Index)
	}
	if tool.stopped {
		return fmt.Errorf("tool delta after stop")
	}
	name, args := "", ""
	if tc.Function != nil {
		name, args = tc.Function.Name, tc.Function.Arguments
	}
	if tool.started {
		if (tc.ID != "" && tc.ID != tool.id) || name != "" {
			return fmt.Errorf("tool identity changed after start")
		}
		tool.read.Write(args)
		emitToolArguments(ctx, events, tool.block, args)
		return nil
	}
	added := len(tc.ID) + len(name) + len(args)
	tool.id += tc.ID
	tool.name += name
	begins := tool.id != "" && tool.name != "" && (tool.arguments != "" || args != "")
	waits := added
	if begins {
		waits -= len(args) // they go out at once: some providers send a call in one piece
	}
	if waits > maxPendingToolBytes-state.toolBytes {
		return fmt.Errorf("incomplete tool state exceeds stream limit")
	}
	state.toolBytes += added
	tool.arguments += args
	tool.read.Write(args)
	if begins {
		startTool(ctx, state, tool, events)
	}
	return nil
}

func startTool(ctx context.Context, state *streamState, tool *streamTool, events chan<- []byte) {
	if state.currentBlockType != "" {
		emit(ctx, events, sseFrame("content_block_stop", ContentBlockStopEvent{Type: "content_block_stop", Index: state.currentBlockIdx}))
		state.currentBlockType = ""
	}
	state.currentBlockIdx++
	tool.block, tool.started = state.currentBlockIdx, true
	name := tool.name
	if original, ok := state.toolNameMapping[name]; ok {
		name = original
	}
	emit(ctx, events, sseFrame("content_block_start", ContentBlockStartEvent{
		Type: "content_block_start", Index: tool.block,
		ContentBlock: ContentBlock{Type: "tool_use", ID: tool.id, Name: name, Input: json.RawMessage("{}")},
	}))
	emitToolArguments(ctx, events, tool.block, tool.arguments)
	state.toolBytes -= len(tool.arguments)
	tool.arguments = ""
}

func emitToolArguments(ctx context.Context, events chan<- []byte, block int, args string) {
	if args == "" {
		return
	}
	emit(ctx, events, sseFrame("content_block_delta", ContentBlockDeltaEvent{
		Type: "content_block_delta", Index: block,
		Delta: ContentDelta{Type: "input_json_delta", PartialJSON: args},
	}))
}

func finishTools(ctx context.Context, state *streamState, events chan<- []byte) error {
	for _, index := range state.toolOrder {
		tool := state.tools[index]
		if tool.stopped {
			continue
		}
		if !tool.started {
			if tool.id == "" || tool.name == "" {
				return fmt.Errorf("stream ended with incomplete tool identity")
			}
			startTool(ctx, state, tool, events)
		}
		emit(ctx, events, sseFrame("content_block_stop", ContentBlockStopEvent{Type: "content_block_stop", Index: tool.block}))
		tool.stopped = true
	}
	return nil
}

// streamStopReason is the stop_reason of the stream for a finish_reason. A stream with a
// call that was cut off says max_tokens, also when the provider said something else beside
// it: the tool runners of the SDKs run the calls of an answer that says tool_use.
func streamStopReason(state *streamState, finishReason string) string {
	reason := reverseMapFinishReasonForStream(finishReason)
	if reason == "refusal" {
		return reason
	}
	for _, tool := range state.tools {
		if tool.read.CutOff() {
			return "max_tokens"
		}
	}
	return reason
}
