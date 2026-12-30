package server

import (
	"bytes"
	"context"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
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
func giveChecksTheAnswer(ctx context.Context, rc *models.RequestContext, answer *models.ChatCompletionResponse) {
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
	inspectOutput(ctx, rc)
}

// giveChecksTheStreamedAnswer puts the answer a stream sent, as capture
// assembled it, on rc.Response, after the handler set the stream's usage
// there. A stream that sent nothing that a check reads leaves rc as it is. ctx is that of
// the checks (checksContext).
func giveChecksTheStreamedAnswer(ctx context.Context, rc *models.RequestContext, capture *streamCapture) {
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
	defer answer.CheckTurn(ctx, capture.size)()
	capture.applyTo(rc.Response)
	completeOutputInspection(rc)
}

// maxSSELineBytes bounds one line of a relayed stream that is held while its end is
// awaited (firstTokenWatch).
const maxSSELineBytes = 4 << 20

// sseAnswer assembles the answer of a server-sent-event stream the gateway
// relays as the provider sent it, from the events that go to the client, into a
// streamCapture, under its bound. It is nil when no check reads the answer, and its
// methods are safe on nil.
type sseAnswer struct {
	capture *streamCapture
	events  nativeEvents
	ended   bool
}

func newSSEAnswer(enabled bool, events func(*streamCapture) nativeEvents) *sseAnswer {
	if !enabled {
		return nil
	}
	capture := newStreamCapture(true)
	capture.closesCalls = true
	return &sseAnswer{capture: capture, events: events(capture)}
}

// read takes the next event.
func (a *sseAnswer) read(ev streaming.Event) {
	if a == nil {
		return
	}
	if bytes.IndexByte(ev.Raw, '\r') >= 0 { // it can end a line, also without a newline
		ev.Raw = bytes.ReplaceAll(bytes.ReplaceAll(ev.Raw, []byte("\r\n"), []byte("\n")), []byte("\r"), []byte("\n"))
	}
	for line := range bytes.Lines(ev.Raw) {
		if !eventLine(line) {
			a.events.unread(line)
		}
	}
	data := ev.Data()
	if a.events.read(data) {
		return
	}
	if bytes.IndexByte(data, '\n') < 0 {
		a.events.unread(data)
		return
	}
	for line := range bytes.SplitSeq(data, []byte("\n")) { // as a client that takes each line for an event
		if !a.events.read(line) {
			a.events.unread(line)
		}
	}
}

// holdAll makes the assembly hold what a held stream may hold
// (streamCapture.holdAll). Safe on nil.
func (a *sseAnswer) holdAll(rc *models.RequestContext, all *heldMemory) {
	if a != nil {
		a.capture.holdAll(rc, all)
	}
}

// complete reports whether the checks can read everything of the answer that the client
// got: nothing was over the bounds, or in a form that is not known. A call that was cut
// off is read as far as it came, and one without a name is refused by the rules that go by
// the name. True on nil, where nothing is assembled because no check reads the answer.
func (a *sseAnswer) complete() bool {
	return a == nil || !a.capture.truncated
}

// giveTo ends the assembly and puts the answer on rc.Response
// (giveChecksTheStreamedAnswer).
func (a *sseAnswer) giveTo(ctx context.Context, rc *models.RequestContext) {
	if a == nil {
		return
	}
	if !a.ended {
		a.ended = true
		a.events.end()
	}
	giveChecksTheStreamedAnswer(ctx, rc, a.capture)
}
