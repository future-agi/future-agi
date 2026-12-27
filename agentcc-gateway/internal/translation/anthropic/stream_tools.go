package anthropic

import (
	"context"
	"encoding/json"
	"fmt"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/translation"
)

// maxPendingToolBytes bounds the arguments that wait, those of all calls of a stream
// together: they come before the id or the name of their call.
const maxPendingToolBytes = 64 * 1024

// maxToolIdentityBytes bounds one id and one name. The signature of the thoughts of
// Google's models stands in the id: it is as long as one event of theirs allows, and
// longer by the way it is written.
const maxToolIdentityBytes = 2 << 20

const maxStreamTools = 128

type streamTool struct {
	id, name, arguments string
	block               int
	waits               int // bytes of arguments that count for maxPendingToolBytes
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
	// Some providers repeat the id or the name on each piece: that is no other one.
	id := tc.ID
	if id == tool.id {
		id = ""
	}
	if name == tool.name {
		name = ""
	}
	if tool.started {
		if id != "" || name != "" {
			return fmt.Errorf("tool identity changed after start")
		}
		tool.read.Write(args)
		emitToolArguments(ctx, events, tool.block, args)
		return nil
	}
	tool.id += id
	tool.name += name
	if max(len(tool.id), len(tool.name)) > maxToolIdentityBytes {
		return fmt.Errorf("tool identity exceeds stream limit")
	}
	begins := tool.id != "" && tool.name != "" && (tool.arguments != "" || args != "")
	// What goes out at once does not wait: some providers send a call in one piece.
	if !begins {
		if len(args) > maxPendingToolBytes-state.toolBytes {
			return fmt.Errorf("incomplete tool state exceeds stream limit")
		}
		state.toolBytes += len(args)
		tool.waits += len(args)
	}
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
	state.toolBytes -= tool.waits
	tool.arguments, tool.waits = "", 0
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
	if reason != "refusal" && state.cutInACall() {
		return "max_tokens"
	}
	return reason
}

// cutInACall reports whether the arguments of a call end in the middle.
func (s *streamState) cutInACall() bool {
	for _, tool := range s.tools {
		if tool.read.CutOff() {
			return true
		}
	}
	return false
}
