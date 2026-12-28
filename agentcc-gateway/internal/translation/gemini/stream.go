package gemini

import (
	"cmp"
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"net/http"
	"slices"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/translation"
)

// StreamEventsFromCanonical converts a channel of OpenAI StreamChunks into
// Gemini SSE event bytes.
//
// Gemini's SSE format is simpler than Anthropic's: each event is a single
// GenerateContentResponse JSON object on a "data: {...}\n\n" line — no
// event-type framing, no per-content-block start/stop events.
//
// The main complexity is tool-call argument accumulation: OpenAI streams
// arguments in fragments; we must buffer them and only emit the functionCall
// part on the terminal chunk (when finish_reason arrives).
func (t *Translator) StreamEventsFromCanonical(
	ctx context.Context,
	rc *models.RequestContext,
	chunks <-chan models.StreamChunk,
) (<-chan []byte, <-chan error) {
	return t.StreamEventsFromCanonicalWithProviderErrors(ctx, rc, chunks, nil)
}

// StreamEventsFromCanonicalWithProviderErrors owns the provider error channel
// while translating. Forward a failure separately so the caller can drain
// real events, but never synthesize a function call from an interrupted stream.
func (t *Translator) StreamEventsFromCanonicalWithProviderErrors(
	ctx context.Context,
	rc *models.RequestContext,
	chunks <-chan models.StreamChunk,
	providerErrors <-chan error,
) (<-chan []byte, <-chan error) {
	redactForCaller := models.CallerRedactor(ctx, rc)
	outCh := make(chan []byte, 32)
	errCh := make(chan error, 1)

	go func() {
		// Close order matters: outCh (events) must close BEFORE errCh so the
		// handler's select drains all buffered events before seeing the
		// err-channel terminator. LIFO: registered first runs last → errCh last.
		defer close(errCh)
		defer close(outCh)

		state := &streamAccumulator{
			toolArgs: make(map[int]*toolCallAccum),
			sentAt:   time.Now(),
		}

		// send puts ev out. It is false when ctx has ended and there is no room for it.
		send := func(ev []byte) bool {
			if ev == nil {
				return true
			}
			select {
			case outCh <- ev:
			default:
				select {
				case outCh <- ev:
				case <-ctx.Done():
					return false
				}
			}
			answer.Taken(ctx, outCh, len(ev))
			return true
		}

		var providerErr error
		var waited <-chan time.Time // the text that waits has waited for longestWait
		for {
			select {
			case <-ctx.Done():
				send(state.textLeft())
				return
			case <-waited:
				if waited = nil; !send(state.textLeft()) {
					return
				}
			case err, ok := <-providerErrors:
				if !ok || err != nil {
					providerErrors = nil
					providerErr = err
				}
			case chunk, ok := <-chunks:
				if !ok {
					// Providers send an error before closing chunks. Check it
					// here too, in case this select took the close first.
					select {
					case providerErr = <-providerErrors:
					default:
					}
					if providerErr != nil {
						send(state.textLeft()) // the provider has written it
						errCh <- providerErr
						return
					}
					if ctx.Err() != nil {
						send(state.textLeft())
						return
					}
					// Only a clean end can complete the buffered tool call.
					send(state.end())
					return
				}

				ev, err := state.handleChunk(chunk)
				if err != nil {
					// Emit a Gemini-format error event then stop.
					ev = buildErrorEvent(redactForCaller, err)
				}
				if !send(ev) || err != nil {
					return
				}
				if waited = nil; state.held != "" {
					waited = time.After(longestWait)
				}
			}
		}
	}()

	return outCh, errCh
}

// ── accumulator ──────────────────────────────────────────────────────────────

type toolCallAccum struct {
	index int
	id    string
	name  string
	args  strings.Builder
}

// streamAccumulator makes the events of a stream. Every one has content with a part,
// as Google's have: the chat of the google-genai SDK drops the whole turn from its
// history, the user's question with it, when one event has none. So what brings no
// part (a role, a fragment of a call) waits for the next event, and the end of the answer
// is one event with its finishReason, the calls and the usage. No event before it has the
// usage: a client can count it once more for each event that comes after without one.
//
// A text beside a finish_reason waits for the next chunk. When it was the last one, it
// goes out with the end: older SDKs of Google drop a turn with an empty text in it. A text
// waits no longer than that, as some servers write a finish_reason on every chunk, and
// never longer than longestWait, as some leave the stream open after their last text.
type streamAccumulator struct {
	toolArgs map[int]*toolCallAccum // the latest call of each number
	earlier  []*toolCallAccum       // whole calls whose number another one has taken
	from     *int                   // the index of the one candidate that the answer has
	usage    *models.Usage          // of the stream so far
	unsent   bool                   // usage has not gone out yet
	blank    bool                   // a chunk had an empty finish_reason, as some servers write it on each
	last     *geminiCandidate       // the end of the answer; it waits for the usage
	said     string                 // the latest reason that the provider gave
	ended    bool                   // last has gone out
	held     string                 // the text beside the latest finish_reason
	sentAt   time.Time              // of the latest event, or the start
}

// longestWait is how long a text beside a finish_reason waits for the next chunk.
const longestWait = time.Second

// longestQuiet is how long a stream that brings only fragments of a call, or a
// model's thoughts, sends nothing. Either can take minutes, and a proxy on the way
// ends a connection that looks dead. After it an event with an empty text goes out.
const longestQuiet = 10 * time.Second

// handleChunk processes one OpenAI StreamChunk and returns its event, or nil.
func (a *streamAccumulator) handleChunk(chunk models.StreamChunk) ([]byte, error) {
	if chunk.Usage != nil {
		a.usage, a.unsent = models.MergeUsage(a.usage, chunk.Usage), true
	}
	text, held, ends := a.held, "", false
	if sc := a.choice(chunk); sc != nil {
		if content := sc.Delta.Content; content != nil && sc.FinishReason != nil {
			held = *content
		} else if content != nil {
			text += *content
		}
		a.addCalls(sc.Delta.ToolCalls)
		if sc.FinishReason != nil && *sc.FinishReason == "" {
			a.blank = true // no end: the server only names the field
		} else if ends = sc.FinishReason != nil; ends {
			if a.last == nil {
				a.last = &geminiCandidate{Content: geminiContent{Role: "model"}}
			}
			reason := mapFinishReasonToGemini(*sc.FinishReason)
			// Another reason after the end went out makes another end: the last one counts.
			// The same one again does not take back what a call that was left out has said.
			if reason != a.said {
				a.said = reason
				a.ended = a.ended && reason == a.last.FinishReason
				a.last.FinishReason = reason
			}
		}
	}
	a.held = held
	// A usage that comes with a text or a piece of a call is not the end: some servers
	// write it, and a finish_reason, on every chunk.
	if a.last != nil && !a.ended && chunk.Usage != nil && held == "" && (len(a.toolArgs) == 0 || len(chunk.Choices) == 0) {
		return a.finish(text)
	}
	if text == "" && (held != "" || ends || time.Since(a.sentAt) < longestQuiet) {
		return nil, nil // what this chunk brought goes out with the next one, or the end
	}
	return a.event(&geminiCandidate{Content: geminiContent{Role: "model", Parts: []geminiPart{{Text: text}}}}, false)
}

// choice is what chunk brings of the candidate that came first, or nil. The pieces of
// others, which come in turn with it, are left out, as in an answer that is not streamed.
func (a *streamAccumulator) choice(chunk models.StreamChunk) *models.StreamChoice {
	for i := range chunk.Choices {
		c := &chunk.Choices[i]
		if a.from == nil {
			a.from = &c.Index
		}
		if c.Index == *a.from {
			return c
		}
	}
	return nil
}

// textLeft is the event of the text that still waits, or nil.
func (a *streamAccumulator) textLeft() []byte {
	if a.held == "" {
		return nil
	}
	ev, _ := a.event(&geminiCandidate{Content: geminiContent{Role: "model", Parts: textParts(a.held)}}, false)
	a.held = ""
	return ev
}

// textParts is text as parts: none for an empty one.
func textParts(text string) []geminiPart {
	if text == "" {
		return nil
	}
	return []geminiPart{{Text: text}}
}

// addCalls keeps the fragments of the calls. A call goes out whole, at the end.
func (a *streamAccumulator) addCalls(deltas []models.ToolCallDelta) {
	for _, tcd := range deltas {
		acc, exists := a.toolArgs[tcd.Index]
		if exists && acc.isFollowedBy(tcd) {
			a.earlier, exists = append(a.earlier, acc), false
		}
		if !exists {
			acc = &toolCallAccum{index: tcd.Index}
			a.toolArgs[tcd.Index] = acc
		}
		if acc.id == "" {
			acc.id = tcd.ID
		}
		if tcd.Function != nil {
			if tcd.Function.Name != "" {
				acc.name = tcd.Function.Name
			}
			acc.args.WriteString(tcd.Function.Arguments)
		}
	}
}

// isFollowedBy reports whether tcd begins another call under the same number, as some
// servers write parallel calls: a new id and a name, after arguments that are whole. A new
// id alone begins none, because others write one on each piece.
func (c *toolCallAccum) isFollowedBy(tcd models.ToolCallDelta) bool {
	return tcd.ID != "" && c.id != "" && tcd.ID != c.id && tcd.Function != nil && tcd.Function.Name != "" && json.Valid([]byte(c.args.String()))
}

// calls returns the calls so far as parts, in their order, and forgets them. One that
// cannot be read is left out, and the end of the answer says why.
func (a *streamAccumulator) calls() []geminiPart {
	var parts []geminiPart
	calls := slices.AppendSeq(a.earlier, maps.Values(a.toolArgs))
	slices.SortStableFunc(calls, func(x, y *toolCallAccum) int { return cmp.Compare(x.index, y.index) })
	for i, acc := range calls {
		parts, a.last.FinishReason = addCall(parts, a.last.FinishReason, i == len(calls)-1, acc.id, acc.name, acc.args.String())
	}
	a.toolArgs, a.earlier = make(map[int]*toolCallAccum), nil
	return parts
}

// finish sends the end of the answer, with text, what is left of it, and the calls. One
// that ended by itself has a part, an empty text when there is nothing else, as Google
// sends it. A blocked one has none, there too.
func (a *streamAccumulator) finish(text string) ([]byte, error) {
	a.ended = true
	a.last.Content.Parts = append(textParts(text), a.calls()...)
	if len(a.last.Content.Parts) == 0 {
		a.last.Content.Parts = nothingLeft(a.last.FinishReason)
	}
	return a.event(a.last, true)
}

// end returns what is left when the stream has ended: the end of the answer, calls that
// got no finish_reason or an empty one, or a late usage.
func (a *streamAccumulator) end() []byte {
	if a.last == nil && (len(a.toolArgs) > 0 || a.blank) {
		a.last = &geminiCandidate{Content: geminiContent{Role: "model"}, FinishReason: "STOP"}
	}
	var ev []byte
	var err error
	switch {
	case a.last != nil && !a.ended:
		ev, err = a.finish(a.held)
	case a.ended && (a.unsent || a.held != "" || len(a.toolArgs) > 0):
		said := a.last.FinishReason
		late := &geminiCandidate{Content: geminiContent{Role: "model", Parts: append(textParts(a.held), a.calls()...)}}
		if len(late.Content.Parts) == 0 {
			late.Content.Parts = []geminiPart{{}}
		}
		if a.last.FinishReason != said {
			late.FinishReason = a.last.FinishReason // a late call was left out
		}
		ev, err = a.event(late, true)
	case a.unsent:
		ev, err = a.event(nil, true)
	}
	if err != nil {
		return nil
	}
	return ev
}

// event is the SSE event of candidate, nil for none, at the end with the usage that has
// not gone out yet.
func (a *streamAccumulator) event(candidate *geminiCandidate, atEnd bool) ([]byte, error) {
	gr := geminiResponse{}
	if candidate != nil {
		gr.Candidates = []geminiCandidate{*candidate}
	}
	if atEnd && a.unsent {
		gr.UsageMetadata = usageMetadata(a.usage)
		// A usage that came in two halves has the total of the second one only.
		gr.UsageMetadata.TotalTokenCount = max(a.usage.TotalTokens, a.usage.PromptTokens+a.usage.CompletionTokens)
		a.unsent = false
	}
	a.sentAt = time.Now()
	return sseEvent(gr)
}

// ── helpers ──────────────────────────────────────────────────────────────────

// sseEvent marshals a GenerateContentResponse and wraps it in a Gemini SSE line.
// Format: "data: <json>\n\n"
func sseEvent(gr geminiResponse) ([]byte, error) {
	b, err := json.Marshal(gr)
	if err != nil {
		return nil, err
	}
	return []byte(fmt.Sprintf("data: %s\n\n", string(b))), nil
}

// buildErrorEvent converts an error into a Gemini SSE error payload.
// Format: data: {"error":{"code":...,"message":"...","status":"INTERNAL"}}\n\n
func buildErrorEvent(redact func(string) string, err error) []byte {
	if redact == nil {
		redact = models.RedactForCaller
	}
	code := http.StatusInternalServerError
	msg := redact(err.Error())
	status := "INTERNAL"

	// If it's a translation.ErrNotImplemented, use 501.
	if err == translation.ErrNotImplemented {
		code = http.StatusNotImplemented
		status = "UNIMPLEMENTED"
	}

	resp := geminiErrorResponse{
		Error: geminiErrorDetail{
			Code:    code,
			Message: msg,
			Status:  status,
		},
	}
	b, _ := json.Marshal(resp)
	return []byte(fmt.Sprintf("data: %s\n\n", string(b)))
}
