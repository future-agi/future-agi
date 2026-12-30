package server

import (
	"bytes"
	"context"
	"fmt"
	"log/slog"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

// A stream that a blocking check on the answer reads is held.
// A check on the answer reads the whole answer, which a stream has only once
// it ends, so a stream relayed as it comes would hand the client the text of
// an answer the check then blocks. When such a check applies
// (rc.Flags.AnswerBlockers, or a streaming checker that stops streams), the
// handler writes the stream into a heldStream instead: the response's status
// and headers go out as before, its body waits. Once the stream has ended
// and the post-plugins have run on the assembled answer, the handler settles
// it: a passing answer is written as it would have been, frame for frame; a
// blocked one is dropped, and the client gets only the route's error event.
// A request with no blocking check on the answer is never held.

// maxHeldStreamBytes bounds what a held stream buffers: 10 MiB, what the
// gateway reads of a provider's non-streamed answer (each provider reads one
// through io.LimitReader(resp.Body, 10*1024*1024)). A held stream over it is
// refused with the guardrail's error rather than relayed unchecked.
const maxHeldStreamBytes = 10 << 20

// The reasons a held stream gives when the checks could not read its whole
// answer (markAnswerUnreadableBecause). The guardrail plugin puts them in its
// refusal, 403 answer_unavailable naming the check.
var (
	answerOverHoldBound = fmt.Sprintf("the streamed answer is over the %d MiB the gateway holds for the checks that read it", maxHeldStreamBytes>>20)
	answerPartlyRead    = "part of the streamed answer could not be assembled for the checks that read it"
)

// heldStream is the client's http.ResponseWriter for a held stream. Header
// and WriteHeader pass through. Write buffers the body, up to
// maxHeldStreamBytes; past it the buffer is dropped and the stream counts as
// over its bound. The bound is for what the checks read: once they run
// (beforeChecks), what the gateway itself still adds is never dropped. Flush
// passes through while nothing is buffered, so the headers go out at once, as
// on a stream that is not held. release writes the buffer and lets later
// writes through; discard drops it.
type heldStream struct {
	w       http.ResponseWriter
	flusher http.Flusher
	buf     heldBuffer
	holding bool
	over    bool
	checked bool // the checks run, or have run
	// failure is the provider's own error event, when it ended the stream with one.
	// failureOnly says that nothing else of the stream goes out: the checks could not
	// read the answer before it.
	failure     []byte
	failureOnly bool
}

// failedWith keeps the error event with which the provider ended the stream. Safe on nil.
func (s *heldStream) failedWith(event []byte) {
	if s != nil {
		s.failure = bytes.Clone(event)
	}
}

// chargeFailure says in that event whether the settled call was charged. Safe on nil.
func (s *heldStream) chargeFailure(rc *models.RequestContext) {
	if s != nil && s.failure != nil {
		s.failure = settledError(rc, s.failure)
	}
}

// newHeldStream holds w's body, or returns nil when w cannot flush (the
// handler then answers as it does for any stream on such a writer). What it holds counts
// in all, until rc is released at the latest.
func newHeldStream(rc *models.RequestContext, w http.ResponseWriter, all *heldMemory) *heldStream {
	flusher, ok := w.(http.Flusher)
	if !ok {
		return nil
	}
	s := &heldStream{w: w, flusher: flusher, buf: heldBuffer{all: all}, holding: true}
	rc.AddFinalizer(s.buf.drop)
	return s
}

// holds reports whether the client still gets nothing. Safe on nil.
func (s *heldStream) holds() bool { return s != nil && s.holding }

// inLine is what the line of the streams knows of rc's stream. held is nil when it is not
// held, and ctx is that of the call to the provider: it ends with the request at the latest.
func inLine(ctx context.Context, rc *models.RequestContext, held *heldStream) streaming.Stream {
	return streaming.Stream{Since: rc.StartTime, Org: rc.Metadata["org_id"], Done: ctx.Done(), Held: held.holds}
}

func (s *heldStream) Header() http.Header { return s.w.Header() }

func (s *heldStream) WriteHeader(code int) { s.w.WriteHeader(code) }

func (s *heldStream) Write(p []byte) (int, error) {
	if !s.holding {
		return s.w.Write(p)
	}
	if s.over {
		return len(p), nil
	}
	if !s.checked && s.buf.Len()+len(p) > maxHeldStreamBytes {
		s.over = true
		s.buf.drop()
		return len(p), nil
	}
	return s.buf.Write(p)
}

func (s *heldStream) Flush() {
	if !s.holding || s.buf.Len() == 0 {
		s.flusher.Flush()
	}
}

// release writes what the stream holds to the client and lets later writes
// through. Safe on nil.
func (s *heldStream) release() {
	if s == nil || !s.holding {
		return
	}
	s.holding = false
	if s.buf.Len() > 0 {
		if err := s.buf.writeTo(s.w); err != nil {
			slog.Warn("error writing a held stream", "error", err)
		}
		s.buf.drop()
	}
	s.flusher.Flush()
}

// discard drops what the stream holds and lets later writes through. Safe on
// nil.
func (s *heldStream) discard() {
	if s == nil {
		return
	}
	s.holding = false
	s.buf.drop()
}

// beforeChecks is called right before the post-plugins run on a held
// stream's answer: when the stream went over its bound, or read is false
// (the assembly the checks read is not the whole answer: a choice past
// maxStreamCaptureChoices, an output in a form that is not known, or on a chat stream a
// tool call that is cut off or cannot be told from another), the checks cannot read what
// the client would get, and the guardrail plugin refuses it
// (answer_unavailable) rather than let it out unchecked. When the provider ended the
// stream with an error of its own, the client gets that error alone instead: it says
// what happened, and whether to try again. Safe on nil.
func (s *heldStream) beforeChecks(rc *models.RequestContext, read bool) {
	if s == nil {
		return
	}
	s.checked = true
	switch {
	case (s.over || !read) && s.failure != nil:
		s.failureOnly = true
	case s.over:
		markAnswerUnreadableBecause(rc, answerOverHoldBound)
	case !read:
		markAnswerUnreadableBecause(rc, answerPartlyRead)
	}
}

// settle ends a held stream once its post-plugins have run: when an output
// check withheld the answer it drops what the stream holds and sends the
// guardrail's error, frame(err) in the route's own format; otherwise it
// releases what the stream holds, as it came. An answer that the checks could not
// read before the provider's own error is dropped too, and that error goes out
// (heldStream.beforeChecks). With held nil (a stream that
// is not held) it does nothing. It reports whether the answer was withheld.
func settleHeldStream(held *heldStream, rc *models.RequestContext, frame func(*models.APIError) []byte) (withheld bool) {
	if held == nil {
		return false
	}
	event := held.failure
	if apiErr := withheldAnswerError(rc); apiErr != nil {
		event = frame(apiErr)
	} else if !held.failureOnly {
		held.release()
		return false
	}
	held.discard()
	if _, err := held.w.Write(event); err != nil {
		slog.Warn("error writing the guardrail's stream error event", "request_id", rc.RequestID, "error", err)
		return true
	}
	held.flusher.Flush()
	return true
}

// endStream ends a stream that ended normally, once its post-plugins have
// run: a held stream is settled (settleHeldStream); one that is not held gets
// the guardrail's error event after its text when an output check refused
// the answer (endWithheldStream).
func endStream(w http.ResponseWriter, flusher http.Flusher, held *heldStream, rc *models.RequestContext, frame func(*models.APIError) []byte) {
	if held != nil {
		settleHeldStream(held, rc, frame)
		return
	}
	endWithheldStream(w, flusher, rc, frame)
}

// checksContext is the context a stream's post-plugins run on. For a held
// stream it is always one the request's end does not cancel, with ctx's
// values: the request's deadline, or a client gone, may end the request
// before the checks start or while one is still running, and the checks
// that decide whether a held answer goes out must then run to their end,
// each within its own timeout. They wait for their turns there
// (answer.WithCheckTurns). On ctx, a check cut off by the request's end
// fails, and under fail_open (off by default; an operator or an org may
// set it) a failed check lets the answer through unread. A stream that is
// not held runs them on ctx, or
// on a background context when detach is set (the request's context ended in
// the stream loop).
func checksContext(ctx context.Context, held *heldStream, detach bool) context.Context {
	switch {
	case held != nil:
		return answer.WithCheckTurns(context.WithoutCancel(ctx))
	case detach:
		return context.Background()
	}
	return ctx
}

// holdsTheStream says whether a stream handler holds rc's stream: a check on
// the answer that would block it applies (rc.Flags.AnswerBlockers).
func holdsTheStream(rc *models.RequestContext) bool {
	return rc.Flags.AnswerBlockers != 0
}
