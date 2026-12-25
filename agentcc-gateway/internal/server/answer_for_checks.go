package server

import (
	"bytes"
	"encoding/json"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
	anthropicprov "github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	geminiprov "github.com/futureagi/agentcc-gateway/internal/providers/gemini"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
)

// The output checks read the answer on rc.Response, which the post-plugins
// receive. A handler that relays the provider's own answer (a pass-through:
// /v1/messages to an Anthropic-format provider, /v1beta to a Google-format
// one, /v1/responses) used to put only the answer's usage there, for pricing,
// and a stream put its text there only when the request log kept bodies. So a
// check on the answer passed what it never saw, and the client got the
// answer. When a check reads the answer (rc.Flags.AnswerReaders, set by the
// guardrail plugin before the provider call), these helpers put the answer
// the client gets on rc.Response. The handler still serves the provider's own
// bytes, or the guardrail's error when a check withholds the answer.

// The reasons a handler gives when no output check can read the answer
// (models.RequestContext.MarkAnswerUnavailable). The guardrail plugin puts
// them in its refusal.
const (
	answerUnreadable           = "the gateway could not read the provider's answer"
	answerOfBackgroundResponse = "the answer of a background response does not pass through the gateway; send the request without background"
)

// markAnswerUnreadable records that the answer the provider sent could not be
// read for the output checks, and leaves the post stage a response to
// withhold: the guardrail plugin refuses it when a check on the answer would
// block, rather than let it out unchecked.
func markAnswerUnreadable(rc *models.RequestContext) {
	markAnswerUnreadableBecause(rc, answerUnreadable)
}

// markAnswerUnreadableBecause is markAnswerUnreadable with the reason the
// guardrail plugin's refusal gives.
func markAnswerUnreadableBecause(rc *models.RequestContext, reason string) {
	rc.MarkAnswerUnavailable(reason)
	if rc.Response == nil {
		model := rc.ResolvedModel
		if model == "" {
			model = rc.Model
		}
		rc.Response = &models.ChatCompletionResponse{Object: "chat.completion", Model: model}
	}
}

// giveChecksTheAnswer puts answer, the canonical form of an answer the
// handler relays as the provider sent it, on rc.Response, keeping the model
// and usage the handler already set there for pricing (none when the answer
// reported no usage, so the cost plugin still prices nothing rather than
// zero).
func giveChecksTheAnswer(rc *models.RequestContext, answer *models.ChatCompletionResponse) {
	if answer == nil {
		return
	}
	model, usage := rc.ResolvedModel, (*models.Usage)(nil)
	if model == "" {
		model = rc.Model
	}
	if rc.Response != nil {
		model, usage = rc.Response.Model, rc.Response.Usage
	}
	answer.Model, answer.Usage = model, usage
	rc.Response = answer
	completeOutputInspection(rc)
}

// giveChecksTheStreamedAnswer puts the answer a stream sent, as capture
// assembled it, on rc.Response, after the handler set the stream's usage
// there. A stream that sent nothing that a check reads leaves rc as it is.
func giveChecksTheStreamedAnswer(rc *models.RequestContext, capture *streamCapture) {
	if !capture.hasText() && !capture.hasMoreThanText() {
		return
	}
	if rc.Response == nil {
		model := rc.ResolvedModel
		if model == "" {
			model = rc.Model
		}
		rc.Response = &models.ChatCompletionResponse{Object: "chat.completion", Model: model}
	}
	capture.applyTo(rc.Response)
	completeOutputInspection(rc)
}

// maxSSELineBytes bounds one line of a relayed stream that sseAnswer holds
// while it waits for the line's end. A longer line is skipped.
const maxSSELineBytes = 4 << 20

// sseAnswer assembles the answer of a server-sent-event stream the gateway
// relays as the provider sent it. Each data line goes through decode, which
// turns the event into a canonical chunk (its text, a part of a call, or its finish
// reason), and the chunks go to a streamCapture, under its bound. It is nil when no
// check reads the answer, and its methods are safe on nil.
type sseAnswer struct {
	capture *streamCapture
	decode  func(data []byte) (models.StreamChunk, bool)
	line    []byte // the current line, until its newline arrives
	skip    bool   // the current line passed maxSSELineBytes
	skipped bool   // a line passed maxSSELineBytes, so it was not read
}

func newSSEAnswer(enabled bool, decode func(data []byte) (models.StreamChunk, bool)) *sseAnswer {
	if !enabled {
		return nil
	}
	return &sseAnswer{capture: newStreamCapture(true), decode: decode}
}

// Write takes the next bytes of the relayed stream, which split lines
// anywhere.
func (a *sseAnswer) Write(p []byte) {
	if a == nil {
		return
	}
	for len(p) > 0 {
		end := bytes.IndexByte(p, '\n')
		if end < 0 {
			a.hold(p)
			return
		}
		a.hold(p[:end])
		if !a.skip {
			a.readLine(a.line)
		}
		a.line, a.skip = a.line[:0], false
		p = p[end+1:]
	}
}

func (a *sseAnswer) hold(p []byte) {
	if a.skip {
		return
	}
	if len(a.line)+len(p) > maxSSELineBytes {
		a.line, a.skip, a.skipped = a.line[:0], true, true
		return
	}
	a.line = append(a.line, p...)
}

func (a *sseAnswer) readLine(line []byte) {
	data, ok := bytes.CutPrefix(bytes.TrimSuffix(line, []byte("\r")), []byte("data:"))
	if !ok {
		return
	}
	if chunk, ok := a.decode(bytes.TrimPrefix(data, []byte(" "))); ok {
		a.capture.observe(chunk)
	}
}

// holdAll makes the assembly hold what a held stream may hold
// (streamCapture.holdAll). Safe on nil.
func (a *sseAnswer) holdAll() {
	if a != nil {
		a.capture.holdAll()
	}
}

// complete reports whether the assembly holds the whole answer the stream
// sent: no line was skipped and the capture is complete. True on nil, where
// nothing is assembled because no check reads the answer.
func (a *sseAnswer) complete() bool {
	return a == nil || (!a.skipped && a.capture.complete())
}

// giveTo puts the assembled answer on rc.Response (giveChecksTheStreamedAnswer).
func (a *sseAnswer) giveTo(rc *models.RequestContext) {
	if a == nil {
		return
	}
	giveChecksTheStreamedAnswer(rc, a.capture)
}

// textChunk and finishChunk are a stream's text and its finish reason as
// canonical chunks, for choice index.
func textChunk(index int, text string) models.StreamChunk {
	return models.StreamChunk{Choices: []models.StreamChoice{{Index: index, Delta: models.Delta{Content: &text}}}}
}

// callsChunk is parts of the calls that choice 0 makes. The index of a part tells the
// calls of an answer apart.
func callsChunk(parts ...models.ToolCallDelta) models.StreamChunk {
	return models.StreamChunk{Choices: []models.StreamChoice{{Delta: models.Delta{ToolCalls: parts}}}}
}

// argumentsPart is more of the arguments of the call at index. When the start of that
// call was never sent, the call has no name, and the checks refuse it as one that
// cannot be read.
func argumentsPart(index int, arguments string) models.ToolCallDelta {
	return models.ToolCallDelta{Index: index, Function: &models.FunctionCallDelta{Arguments: arguments}}
}

func finishChunk(index int, finish string) models.StreamChunk {
	return models.StreamChunk{Choices: []models.StreamChoice{{Index: index, FinishReason: &finish}}}
}

// anthropicStreamDecoder decodes the events of one Messages API stream: each text
// delta, the start and the parts of each tool call, and the message's stop reason.
// Thinking deltas are not assembled, as on a chat stream, nor are the tools that the
// provider runs itself, as in an answer that is not streamed.
func anthropicStreamDecoder() func(data []byte) (models.StreamChunk, bool) {
	runsItself := map[int]bool{} // blocks that are no call of the caller's tool
	return func(data []byte) (models.StreamChunk, bool) {
		var ev struct {
			Type         string `json:"type"`
			Index        int    `json:"index"`
			ContentBlock struct {
				Type  string          `json:"type"`
				ID    string          `json:"id"`
				Name  string          `json:"name"`
				Input json.RawMessage `json:"input"`
			} `json:"content_block"`
			Delta struct {
				Type        string `json:"type"`
				Text        string `json:"text"`
				PartialJSON string `json:"partial_json"`
				StopReason  string `json:"stop_reason"`
			} `json:"delta"`
		}
		if json.Unmarshal(data, &ev) != nil {
			return models.StreamChunk{}, false
		}
		switch {
		case ev.Type == "content_block_start" && ev.ContentBlock.Type == "tool_use":
			input := string(ev.ContentBlock.Input)
			if input == "{}" {
				input = "" // its parts follow
			}
			return callsChunk(models.ToolCallDelta{Index: ev.Index, ID: ev.ContentBlock.ID, Type: "function",
				Function: &models.FunctionCallDelta{Name: ev.ContentBlock.Name, Arguments: input}}), true
		case ev.Type == "content_block_start":
			runsItself[ev.Index] = true
		case ev.Type == "content_block_delta" && ev.Delta.Type == "input_json_delta" && ev.Delta.PartialJSON != "" && !runsItself[ev.Index]:
			return callsChunk(argumentsPart(ev.Index, ev.Delta.PartialJSON)), true
		case ev.Type == "content_block_delta" && ev.Delta.Type == "text_delta" && ev.Delta.Text != "":
			return textChunk(0, ev.Delta.Text), true
		case ev.Type == "message_delta" && ev.Delta.StopReason != "":
			return finishChunk(0, anthropicprov.FinishReason(ev.Delta.StopReason)), true
		}
		return models.StreamChunk{}, false
	}
}

// genaiStreamDecoder decodes the events of one streamGenerateContent stream: each
// candidate's text and calls, at the candidate's own index, and its finish reason.
// Gemini sends a call whole, in one part. Thought summaries are kept out of the text,
// as a chat answer keeps them out of its content.
func genaiStreamDecoder() func(data []byte) (models.StreamChunk, bool) {
	calls := map[int]int{} // how many each candidate has made
	return func(data []byte) (models.StreamChunk, bool) {
		var ev struct {
			Candidates []struct {
				Index   *int `json:"index"`
				Content struct {
					Parts []struct {
						Text         string `json:"text"`
						Thought      bool   `json:"thought"`
						FunctionCall *struct {
							ID   string          `json:"id"`
							Name string          `json:"name"`
							Args json.RawMessage `json:"args"`
						} `json:"functionCall"`
					} `json:"parts"`
				} `json:"content"`
				FinishReason string `json:"finishReason"`
			} `json:"candidates"`
		}
		if json.Unmarshal(data, &ev) != nil || len(ev.Candidates) == 0 {
			return models.StreamChunk{}, false
		}
		var chunk models.StreamChunk
		for i, candidate := range ev.Candidates {
			choice := models.StreamChoice{Index: i}
			if candidate.Index != nil {
				choice.Index = *candidate.Index
			}
			var text strings.Builder
			for _, part := range candidate.Content.Parts {
				if !part.Thought {
					text.WriteString(part.Text)
				}
				if call := part.FunctionCall; call != nil {
					choice.Delta.ToolCalls = append(choice.Delta.ToolCalls, models.ToolCallDelta{Index: calls[choice.Index], ID: call.ID, Type: "function",
						Function: &models.FunctionCallDelta{Name: call.Name, Arguments: string(call.Args)}})
					calls[choice.Index]++
				}
			}
			if text.Len() > 0 {
				content := text.String()
				choice.Delta.Content = &content
			}
			if candidate.FinishReason != "" {
				finish := geminiprov.FinishReason(candidate.FinishReason)
				choice.FinishReason = &finish
			}
			chunk.Choices = append(chunk.Choices, choice)
		}
		return chunk, true
	}
}

// responsesStreamDecoder decodes the events of one Responses API stream: each
// output_text delta, the start and the parts of each call, and the finish at
// response.completed (or response.incomplete), with what the completed response has and
// the stream did not send: its text, or a call. Refusal and reasoning deltas are not
// assembled, nor are the tools that the provider runs itself.
func responsesStreamDecoder() func(data []byte) (models.StreamChunk, bool) {
	sawText := false
	calls := map[string]int{} // the index of each call, by the id of its item
	start := func(call openai.ResponsesCall) models.ToolCallDelta {
		index := len(calls)
		calls[call.ItemID] = index
		return models.ToolCallDelta{Index: index, ID: call.ID, Type: call.Type,
			Function: &models.FunctionCallDelta{Name: call.Function.Name, Arguments: call.Function.Arguments}}
	}
	return func(data []byte) (models.StreamChunk, bool) {
		var ev struct {
			Type     string          `json:"type"`
			Delta    json.RawMessage `json:"delta"`
			ItemID   string          `json:"item_id"`
			Item     json.RawMessage `json:"item"`
			Response json.RawMessage `json:"response"`
		}
		if json.Unmarshal(data, &ev) != nil {
			return models.StreamChunk{}, false
		}
		var delta string
		_ = json.Unmarshal(ev.Delta, &delta) // no text in the events that are not read
		switch ev.Type {
		case "response.output_text.delta":
			if delta == "" {
				return models.StreamChunk{}, false
			}
			sawText = true
			return textChunk(0, delta), true
		case "response.output_item.added":
			if call, ok := openai.ResponsesCallOf(ev.Item); ok {
				return callsChunk(start(call)), true
			}
		case "response.function_call_arguments.delta", "response.custom_tool_call_input.delta":
			if delta != "" {
				index, announced := calls[ev.ItemID]
				if !announced {
					index = len(calls)
				}
				return callsChunk(argumentsPart(index, delta)), true
			}
		case "response.completed", "response.incomplete":
			finish := "stop"
			if ev.Type == "response.incomplete" {
				finish = "length"
			}
			chunk := finishChunk(0, finish)
			if !sawText {
				if text := openai.ResponsesStreamAnswerText(ev.Response); text != "" {
					chunk.Choices[0].Delta.Content = &text
				}
			}
			for _, call := range openai.ResponsesCallsOf(ev.Response) {
				if _, seen := calls[call.ItemID]; !seen {
					chunk.Choices[0].Delta.ToolCalls = append(chunk.Choices[0].Delta.ToolCalls, start(call))
				}
			}
			return chunk, true
		}
		return models.StreamChunk{}, false
	}
}
