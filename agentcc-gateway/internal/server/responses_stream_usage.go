package server

// The estimate a budgeted key's streamed POST /v1/responses call is priced on
// when the gateway reads no usage from the stream (CN22c,
// R-CN22c-1; re-homed on this line by MCP-APPS-PLAN adaptation (a)).
//
// The handler prices a stream from the usage its last event reports
// (responsesStreamUsage, responses_usage.go). A stream with no usage the
// gateway can read, cut before its last event or with a last event over the
// line limit, is otherwise unpriced unless prepaid credit pays for it (the
// hold, chargeTheHold). A key with a spend budget must be priced however its
// stream ends, or a client spends past the budget by dropping each stream
// before its usage arrives. Such a stream is priced on an estimate: the
// prompt as the hold estimates it, and the text the stream's deltas carried
// at about 4 characters a token, as a chat stream's estimate counts its
// output (estimatedStreamUsage). So is any other stream that relayed output
// before it ended without usage the gateway can read: the provider bills
// that output, so the stream is priced rather than logged with no tokens.
// Only a stream that relayed none stays unpriced.

import (
	"bytes"
	"context"
	"encoding/json"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

// maxResponsesDeltaLineBytes bounds the stream line responsesStreamOutput
// holds while it waits for the line's end. A delta event carries a few
// tokens; a longer line, such as the last event that carries the whole
// response, is skipped unread and never held.
const maxResponsesDeltaLineBytes = 1 << 20

// responsesStreamOutput counts the characters of the text the relayed
// stream's delta events carried (output text, reasoning, refusals, tool-call
// arguments: every event's string "delta"). Every stream is counted: an
// upstream reports usage only in its last event, so a stream cut before it
// is priced from this count. With blocks it reads a native Anthropic
// Messages stream instead, counting the text, partial_json and thinking of
// each content_block_delta's object delta.
type responsesStreamOutput struct {
	line            []byte // the current line, until its newline arrives
	skip            bool   // the current line passed maxResponsesDeltaLineBytes
	blocks          bool   // an Anthropic Messages stream
	chars           int
	reasoningEvents int
	webSearches     int
	toolEvents      int
	partialImages   int
	seenWebSearch   map[string]struct{}
}

// hasHiddenWork reports whether the stream relayed non-text provider work
// (hidden/encrypted reasoning, web/file searches, server tools, or partial
// images) whose cost cannot be inferred from visible text deltas alone.
func (o *responsesStreamOutput) hasHiddenWork() bool {
	return o.reasoningEvents > 0 || o.webSearches > 0 || o.toolEvents > 0 || o.partialImages > 0
}

// hasAnyOutput reports whether the stream relayed any text or hidden provider work.
func (o *responsesStreamOutput) hasAnyOutput() bool {
	return o.chars > 0 || o.hasHiddenWork()
}

// event takes the next event of a Messages stream.
func (o *responsesStreamOutput) event(ev streaming.Event) {
	if ev.TextDelta && len(ev.Raw) <= maxResponsesDeltaLineBytes {
		o.chars += ev.TextSize
		return
	}
	// The line that a cut left without its end is never read, so it is not kept.
	o.Write(ev.Raw[:bytes.LastIndexByte(ev.Raw, '\n')+1])
}

// Write takes the next bytes of the relayed stream, which split lines
// anywhere.
func (o *responsesStreamOutput) Write(p []byte) {
	for len(p) > 0 {
		end := bytes.IndexByte(p, '\n')
		if end < 0 {
			o.hold(p)
			return
		}
		o.hold(p[:end])
		if !o.skip {
			o.readLine(o.line)
		}
		o.line, o.skip = emptied(o.line), false
		p = p[end+1:]
	}
}

// emptied is line for the next one, without the memory of a large line.
func emptied(line []byte) []byte {
	if !answer.Small(cap(line)) {
		return nil
	}
	return line[:0]
}

func (o *responsesStreamOutput) hold(p []byte) {
	if o.skip {
		return
	}
	if len(o.line)+len(p) > maxResponsesDeltaLineBytes {
		o.line, o.skip = o.line[:0], true
		return
	}
	o.line = append(o.line, p...)
}

var (
	responsesDeltaField       = []byte(`"delta"`)
	responsesPartialImgField  = []byte(`"partial_image_b64"`)
	responsesReasoningNeedle  = []byte(`"reasoning`)
	responsesWebSearchNeedle  = []byte(`web_search_call`)
	responsesFileSearchNeedle = []byte(`file_search_call`)
	responsesCodeInterpNeedle = []byte(`code_interpreter_call`)
	responsesMCPCallNeedle    = []byte(`mcp_call`)
	responsesImageGenNeedle   = []byte(`image_generation_call`)
	responsesEncryptedNeedle  = []byte(`"encrypted_content"`)
)

// readLine counts the string delta of a data line and tracks hidden reasoning,
// server tool calls, and partial image outputs so streams cut before terminal
// usage never bill zero for unseen provider work.
func (o *responsesStreamOutput) readLine(line []byte) {
	data, ok := bytes.CutPrefix(bytes.TrimSuffix(line, []byte("\r")), []byte("data:"))
	if !ok {
		return
	}
	if o.blocks {
		if !bytes.Contains(data, responsesDeltaField) {
			return
		}
		var ev struct {
			Type  string `json:"type"`
			Delta struct {
				Text        string `json:"text"`
				PartialJSON string `json:"partial_json"`
				Thinking    string `json:"thinking"`
			} `json:"delta"`
		}
		if json.Unmarshal(bytes.TrimSpace(data), &ev) == nil && ev.Type == "content_block_delta" {
			o.chars += len(ev.Delta.Text) + len(ev.Delta.PartialJSON) + len(ev.Delta.Thinking)
		}
		return
	}
	hasDelta := bytes.Contains(data, responsesDeltaField)
	hasHidden := bytes.Contains(data, responsesPartialImgField) ||
		bytes.Contains(data, responsesReasoningNeedle) ||
		bytes.Contains(data, responsesWebSearchNeedle) ||
		bytes.Contains(data, responsesFileSearchNeedle) ||
		bytes.Contains(data, responsesCodeInterpNeedle) ||
		bytes.Contains(data, responsesMCPCallNeedle) ||
		bytes.Contains(data, responsesImageGenNeedle) ||
		bytes.Contains(data, responsesEncryptedNeedle)
	if !hasDelta && !hasHidden {
		return
	}
	var ev struct {
		Type            string          `json:"type"`
		ItemID          string          `json:"item_id"`
		Delta           json.RawMessage `json:"delta"`
		PartialImageB64 string          `json:"partial_image_b64"`
		Item            struct {
			ID               string `json:"id"`
			Type             string `json:"type"`
			EncryptedContent string `json:"encrypted_content"`
		} `json:"item"`
	}
	if json.Unmarshal(bytes.TrimSpace(data), &ev) != nil {
		return
	}
	if len(ev.Delta) > 0 && ev.Delta[0] == '"' {
		var s string
		if json.Unmarshal(ev.Delta, &s) == nil {
			o.chars += len(s)
		}
	}
	if ev.PartialImageB64 != "" || ev.Type == "response.image_generation_call.partial_image" {
		o.partialImages++
	}
	if strings.HasPrefix(ev.Type, "response.reasoning") || ev.Item.Type == "reasoning" || ev.Item.EncryptedContent != "" {
		o.reasoningEvents++
	}
	if strings.HasPrefix(ev.Type, "response.web_search_call.") || ev.Item.Type == "web_search_call" {
		id := ev.ItemID
		if id == "" {
			id = ev.Item.ID
		}
		if id != "" {
			if o.seenWebSearch == nil {
				o.seenWebSearch = make(map[string]struct{})
			}
			if _, dup := o.seenWebSearch[id]; !dup {
				o.seenWebSearch[id] = struct{}{}
				o.webSearches++
			}
		} else if ev.Type == "response.web_search_call.completed" || ev.Item.Type == "web_search_call" {
			o.webSearches++
		}
	}
	if strings.HasPrefix(ev.Type, "response.file_search_call.") ||
		strings.HasPrefix(ev.Type, "response.code_interpreter_call.") ||
		strings.HasPrefix(ev.Type, "response.mcp_call.") ||
		strings.HasPrefix(ev.Type, "response.image_generation_call.") ||
		ev.Item.Type == "file_search_call" ||
		ev.Item.Type == "code_interpreter_call" ||
		ev.Item.Type == "mcp_call" ||
		ev.Item.Type == "image_generation_call" {
		o.toolEvents++
	}
}

// estimatedResponsesStreamUsage is the usage a budgeted key's stream with no
// readable usage is priced on: its prompt as the hold estimates it
// (billing.EstimateInputTokens over the body the provider got, read in the
// chat shape in one pass that the client's hang-up does not cut short, as
// heldResponsesUsage reads it), and outputChars, the text the stream sent,
// at about 4 characters a token.
func estimatedResponsesStreamUsage(ctx context.Context, rc *models.RequestContext, outputChars int) *models.Usage {
	var req *models.ChatCompletionRequest
	if rc.PassThrough != nil {
		req, _ = rc.PassThrough.ChatRequest(context.WithoutCancel(ctx))
	}
	in := billing.EstimateInputTokens(req)
	out := (outputChars + 3) / 4
	return &models.Usage{PromptTokens: in, CompletionTokens: out, TotalTokens: in + out}
}

// estimateBudgetedResponsesStream prices a budgeted key's stream, or any
// stream that relayed output, that reported no usage the gateway could read
// on the estimate: rc.Response's
// usage (set by responsesStreamUsage.applyTo), which the cost plugin prices
// at the model's card and the keyscope plugin adds to the key's spend,
// marked usage_estimated.
func estimateBudgetedResponsesStream(ctx context.Context, rc *models.RequestContext, o *responsesStreamOutput) {
	u := estimatedResponsesStreamUsage(ctx, rc, o.chars)
	if o != nil && o.webSearches > 0 {
		u.ServerToolUse = &models.ServerToolUsage{WebSearchRequests: o.webSearches}
	}
	rc.Response.Usage = u
	rc.SetMetadata("usage_estimated", "true")
}
