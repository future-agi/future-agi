package guardrails

import (
	"context"
	"errors"
	"slices"
	"sync/atomic"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A check runs in a goroutine of its own, and the gateway stops waiting for
// it at its timeout; the goroutine goes on. A check that rewrites what it
// reads (RequestRewriter: pii-detection's mask, redact or hash) writes the
// request's messages, so one that outlived its timeout used to keep writing
// the request the gateway sends (rc.Request, or the request view of a body
// passed through, whose rewrite ApplyChecks writes into the body) while the
// provider call serialized it. Such a check
// on the request now runs on a copy of the messages (isolate), and the copy
// is written back only from a check that returned in time; a check that did
// not refuses the request, since its rewrite was never applied
// (refuseUnappliedRewrite). A check in async mode, which the request never
// waits for, runs on a copy of the messages it reads (snapshot), whatever it
// does, and nothing is written back.
//
// A check on the request that does not rewrite it runs on its own copy of
// the request's fields, taken before it starts: one that outlives its
// timeout reads the request as it was then, not a later check's write-back
// (which replaces the request's messages and never writes into the ones it
// read) nor a field the plugins after the checks set.
//
// What this does not change: a check on the answer (the post stage) runs on
// the answer itself, so one that rewrites it (pii-detection at the post
// stage) still writes the answer itself.

// isolated is a check's input and its own copy of the request, in one
// allocation.
type isolated struct {
	in  CheckInput
	req models.ChatCompletionRequest
}

// isolate is the input a check on the request runs on: input with its own
// copy of the request's fields; for a check that rewrites the request, also
// a copy of the request's messages (and of their tool calls, whose arguments
// a rewrite writes), and commit, which makes the copy, as the check left it,
// the request's messages. commit is nil when the check does not rewrite the
// request; with no request the check runs on input itself.
func isolate(g Guardrail, input *CheckInput) (checkInput *CheckInput, commit func()) {
	if input == nil || input.Request == nil {
		return input, nil
	}
	live := input.Request
	own := &isolated{in: *input, req: *live}
	own.in.Request = &own.req
	if !rewritesRequest(g) {
		return &own.in, nil
	}
	own.req.Messages = copyMessages(live.Messages)
	return &own.in, func() { live.Messages = own.req.Messages }
}

// settling is the input for a check that runs on input, its caller's own copy of
// the request, and can hand over the messages before it reads the rest
// (CheckInput.Settled). When the time limit of the check ended, inTime is what it
// handed over until then, else nil. The check goes on reading and writing its
// request, so input then has a copy of the messages and nothing else of it.
func settling(input *CheckInput) (checkInput *CheckInput, inTime func(ended error) *CheckResult) {
	if input == nil || input.Request == nil {
		return input, func(error) *CheckResult { return nil }
	}
	in, settled := *input, new(atomic.Pointer[CheckResult])
	in.Settled = settled.Store
	return &in, func(ended error) *CheckResult {
		cr := settled.Load()
		if cr == nil || !errors.Is(ended, context.DeadlineExceeded) {
			return nil
		}
		input.Request = &models.ChatCompletionRequest{Messages: copyMessages(in.Request.Messages)}
		return cr
	}
}

// snapshot is input with copies of the request's messages and the answer's
// choices, for a check that runs while the request goes on (async mode):
// whatever it reads or writes is its own.
func snapshot(input *CheckInput) *CheckInput {
	if input == nil {
		return nil
	}
	in := *input
	if input.Request != nil {
		req := *input.Request
		req.Messages = copyMessages(input.Request.Messages)
		in.Request = &req
	}
	if input.Response != nil {
		resp := *input.Response
		resp.Choices = append([]models.Choice(nil), input.Response.Choices...)
		for i := range resp.Choices {
			resp.Choices[i].Message.CloneCalls()
			resp.Choices[i].MessageTexts = slices.Clone(resp.Choices[i].MessageTexts)
		}
		in.Response = &resp
	}
	return &in
}

// copyMessages is msgs in a new slice, each message with its own calls.
// Contents are shared: a check replaces a message's content, it never writes
// into it.
func copyMessages(msgs []models.Message) []models.Message {
	if msgs == nil {
		return nil
	}
	out := make([]models.Message, len(msgs))
	copy(out, msgs)
	for i := range out {
		out[i].CloneCalls()
	}
	return out
}
