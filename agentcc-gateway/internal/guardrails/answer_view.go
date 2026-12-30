package guardrails

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"log/slog"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// answerView is the answer the checks on the answer read. The checks read a
// choice's content; a model's refusal and an audio answer's transcript are
// text the client gets too, so they are read as content: when a choice
// carries one, the view is a copy of the answer whose choices also hold each
// such text as the content of a choice of its own, after the answer's own
// choices. Otherwise it is the answer itself. Audio with no transcript is
// not text the checks can read (unreadableAnswer).
type answerView struct {
	orig  *models.ChatCompletionResponse
	resp  *models.ChatCompletionResponse
	own   int          // how many of resp's choices are the answer's own
	texts []answerText // per added choice: where its text came from
}

// answerText is where an added choice's text is in the answer.
type answerText struct {
	choice     int             // the answer's choice that carries it
	transcript bool            // an audio transcript, else a refusal
	read       json.RawMessage // the content as built, to tell a rewrite
}

func newAnswerView(resp *models.ChatCompletionResponse) *answerView {
	v := &answerView{orig: resp, resp: resp}
	if resp == nil {
		return v
	}
	var added []models.Choice
	add := func(i int, text string, transcript bool) {
		content, _ := json.Marshal(text) // a string always encodes
		added = append(added, models.Choice{Index: resp.Choices[i].Index,
			Message: models.Message{Role: "assistant", Content: content}})
		v.texts = append(v.texts, answerText{choice: i, transcript: transcript, read: content})
	}
	for i, c := range resp.Choices {
		if r := c.Message.Refusal; r != nil && *r != "" {
			add(i, *r, false)
		}
		if a := c.Message.Audio; a != nil && a.Transcript != "" {
			add(i, a.Transcript, true)
		}
	}
	if len(added) == 0 {
		return v
	}
	view := *resp
	view.Choices = append(append(make([]models.Choice, 0, len(resp.Choices)+len(added)), resp.Choices...), added...)
	v.resp, v.own = &view, len(resp.Choices)
	return v
}

// errTranscriptRewrite is a check's rewrite of an audio answer's transcript
// (a remediation), which cannot be applied: the audio would still say it.
var errTranscriptRewrite = errors.New("a check rewrote the transcript of an audio answer, and the gateway cannot rewrite the audio itself")

// writeBack applies to the answer what a check rewrote in the view (a
// remediation, pii-detection's mask): the answer's own choices as the checks
// left them, and a rewritten refusal into the refusal. A rewritten
// transcript is an error (errTranscriptRewrite): the answer is withheld
// rather than served with audio that still says what the check rewrote.
func (v *answerView) writeBack() error {
	if v == nil || v.resp == v.orig {
		return nil
	}
	for k, t := range v.texts {
		got := v.resp.Choices[v.own+k].Message.Content
		if bytes.Equal(got, t.read) {
			continue
		}
		if t.transcript {
			return errTranscriptRewrite
		}
		text, ok := ContentText(got)
		if !ok {
			return errors.New("a check rewrote a refusal into content that is not text")
		}
		refusal := text
		v.resp.Choices[t.choice].Message.Refusal = &refusal
		v.resp.Choices[t.choice].Logprobs = nil
	}
	copy(v.orig.Choices, v.resp.Choices[:v.own])
	return nil
}

// ShapeCheck is implemented by a check that judges the answer's shape (a
// format, a pattern the whole answer must match, a length, the answer's
// JSON) rather than what its text says. A model's refusal is not an answer
// in that shape (structured outputs hand it to the application on
// purpose), so such a check does not read the refusal; it reads the
// content a choice carries (answerInputFor). Every other check reads a
// refusal as content.
type ShapeCheck interface {
	JudgesShape() bool
}

// IsShapeCheck says whether g judges the answer's shape (ShapeCheck).
func IsShapeCheck(g Guardrail) bool {
	s, ok := g.(ShapeCheck)
	return ok && s.JudgesShape()
}

// UnknownKindCheck is implemented by a check whose kind the gateway cannot
// tell: what it judges is set outside the gateway (a Future AGI evaluation
// id, a webhook, an external evaluator). Such a check does not read a
// model's refusal (answerInputFor): it reads the answer as production gave
// it to the checks, which kept no refusal, so a refusal is served as
// production served it.
type UnknownKindCheck interface {
	KindUnknown() bool
}

// IsUnknownKindCheck says whether the gateway cannot tell g's kind
// (UnknownKindCheck).
func IsUnknownKindCheck(g Guardrail) bool {
	u, ok := g.(UnknownKindCheck)
	return ok && u.KindUnknown()
}

// RawAnswerCheck is implemented by a check that sends the answer on as the
// provider gave it (a webhook), so the parts of its content all stay in it.
type RawAnswerCheck interface {
	ReadsRawAnswer() bool
}

// answerCut gives a choice's content as a check that does not read every text
// of the answer reads it, and the texts left out. A nil one leaves it whole.
type answerCut func(content json.RawMessage) (json.RawMessage, []string)

// answerCutFor is g's answerCut. A shape check judges the answer itself, its
// text parts; a check of unknown kind reads no refusal part.
func answerCutFor(g Guardrail, shape bool) answerCut {
	if r, ok := g.(RawAnswerCheck); ok && r.ReadsRawAnswer() {
		return nil
	}
	if shape {
		return models.TextPartsOnly
	}
	return models.WithoutRefusals
}

// answerInputFor is input as check g reads the answer. A shape check and a
// check of unknown kind read the answer without its refusals
// (withoutRefusals): each choice's content and every other choice as
// production gave them to the checks, which kept no refusal; the rest of
// what they read (the request) is unchanged. Of a content that is a list,
// they read what answerCutFor keeps. A shape check also gets the text of the
// refusals and of the other parts apart (CheckInput.Refusals), for its rules
// that judge what the text says. Every other check reads input as it is.
// When a refusal is withheld from a check, a log line says so, with ids and
// the check's kind only.
func answerInputFor(ctx context.Context, g Guardrail, input *CheckInput) *CheckInput {
	if input == nil || input.Response == nil {
		return input
	}
	shape := IsShapeCheck(g)
	if !shape && !IsUnknownKindCheck(g) {
		return input
	}
	v, ok := ctx.Value(answerViewKey{}).(*answerView)
	if !ok || v == nil || input.Response != v.resp {
		return input
	}
	cut := answerCutFor(g, shape)
	answer, withheld := v.withoutRefusals(shape, cut)
	if answer == v.resp {
		return input
	}
	kind := "unknown"
	if shape {
		kind = "shape"
	}
	if withheld > 0 {
		slog.InfoContext(ctx, "model refusal withheld from an output check",
			"request_id", models.GetRequestID(ctx),
			"org_id", input.Metadata["org_id"],
			"check", g.Name(),
			"check_kind", kind,
			"refusals", withheld,
		)
	}
	cp := *input
	cp.Response = answer
	if shape {
		cp.Refusals = v.refusals(cut)
	}
	return &cp
}

// refusals are the texts of the answer's refusals and those that cut leaves
// out, in choice order.
func (v *answerView) refusals(cut answerCut) []string {
	var out []string
	for _, c := range v.resp.Choices[:v.ownCount()] {
		if r := c.Message.Refusal; r != nil && *r != "" {
			out = append(out, *r)
		}
		if cut != nil {
			_, texts := cut(c.Message.Content)
			out = append(out, texts...)
		}
	}
	return out
}

// withoutRefusals is the answer without its refusals, as production (which
// kept no refusal) gave it to the checks, and how many choices with a refusal
// it has: the answer's own choices, each with its refusal left out of a copy
// (the answer keeps it) and with what cut keeps of its content, and the
// transcripts the view adds. When dropEmpty is set (a shape check), a choice
// that carries a refusal and no other content is left out too, with its
// transcript. The view itself, and 0, when there is nothing to leave out.
func (v *answerView) withoutRefusals(dropEmpty bool, cut answerCut) (*models.ChatCompletionResponse, int) {
	out := *v.resp
	out.Choices = nil
	kept := make(map[int]bool, v.ownCount())
	withheld, leftOut := 0, false
	for i, c := range v.resp.Choices[:v.ownCount()] {
		refused := c.Message.Refusal != nil && *c.Message.Refusal != ""
		content, rest := c.Message.Content, c.Message.Content
		if cut != nil {
			var refusals, texts []string
			rest, refusals = models.WithoutRefusals(content)
			content, texts = cut(content)
			refused = refused || len(refusals) > 0
			leftOut = leftOut || len(texts) > 0
		}
		if refused {
			withheld++
			if dropEmpty && !hasContent(rest) {
				continue
			}
			c.Message.Refusal = nil // c is a copy: the answer keeps its refusal
		}
		c.Message.Content = content
		kept[i] = true
		out.Choices = append(out.Choices, c)
	}
	if withheld == 0 && !leftOut {
		return v.resp, 0
	}
	for k, t := range v.texts {
		if t.transcript && kept[t.choice] {
			out.Choices = append(out.Choices, v.resp.Choices[v.own+k])
		}
	}
	return &out, withheld
}

// hasContent says whether a message's content is set: neither absent nor
// JSON null.
func hasContent(content json.RawMessage) bool {
	t := bytes.TrimSpace(content)
	return len(t) > 0 && !bytes.Equal(t, []byte("null"))
}

// ownCount is how many of the view's choices are the answer's own.
func (v *answerView) ownCount() int {
	if v.resp == v.orig {
		return len(v.resp.Choices)
	}
	return v.own
}

// unreadableAnswer says whether a choice of resp carries audio with no
// transcript, which no check on the answer can read.
func unreadableAnswer(resp *models.ChatCompletionResponse) bool {
	if resp == nil {
		return false
	}
	for _, c := range resp.Choices {
		if a := c.Message.Audio; a != nil && a.Transcript == "" {
			return true
		}
	}
	return false
}

type answerViewKey struct{}

// withAnswerView puts the answer the checks on the answer read on ctx, for
// the organization's checks (runOrgGuardrails).
func withAnswerView(ctx context.Context, v *answerView) context.Context {
	return context.WithValue(ctx, answerViewKey{}, v)
}

// answerForChecks is the answer the checks on the answer read: ctx's view,
// or rc.Response.
func answerForChecks(ctx context.Context, rc *models.RequestContext) *models.ChatCompletionResponse {
	if v, ok := ctx.Value(answerViewKey{}).(*answerView); ok && v != nil && v.orig == rc.Response {
		return v.resp
	}
	return rc.Response
}
