package server

import (
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

type releasePayload map[string]any

// What a change of the request or of its receipt does to an answer, by when it comes.
func TestInspectionWriter_ComparesTheRequestUntilTheAnswerIsOnItsWay(t *testing.T) {
	const in, out = models.InspectionInput, models.InspectionOutput
	type step func(s *models.InspectionState, request, answer releasePayload)
	change := func(_ *models.InspectionState, request, _ releasePayload) { request["text"] = "other" }
	undecide := func(s *models.InspectionState, request, _ releasePayload) { s.Complete(in, request) }
	decide := func(s *models.InspectionState, request, _ releasePayload) {
		s.Complete(in, request)
		s.Decide(in, request)
	}
	spoil := func(s *models.InspectionState, request, _ releasePayload) {
		s.Amend(in, func() { request["limit"] = func() {} })
	}
	both := func(steps ...step) step {
		return func(s *models.InspectionState, request, answer releasePayload) {
			for _, do := range steps {
				do(s, request, answer)
			}
		}
	}
	for _, tc := range []struct {
		name                  string
		first, header, answer step // before the header, after it, and after the first part of the answer
		output, optional      bool // the policy checks the answer too; no policy requires the request's check yet
		want                  string
	}{
		{name: "no change", want: "first second"},
		{name: "changed before the header", first: change, want: "input_guardrail_unsupported"},
		{name: "changed by the gateway itself to what cannot be encoded, before the header", first: spoil, want: "input_guardrail_unsupported"},
		{name: "not decided before the header", first: undecide, want: "input_guardrail_unsupported"},
		{name: "request and answer both not decided before the header", output: true, first: both(undecide, func(s *models.InspectionState, _, answer releasePayload) { s.Complete(out, answer) }), want: "input_guardrail_unsupported"},
		{name: "answer not decided before the header", output: true, first: func(s *models.InspectionState, _, answer releasePayload) { s.Complete(out, answer) }, want: "output_guardrail_unsupported"},
		{name: "changed after the header, before the answer", header: change, want: ""},
		{name: "not decided after the header, before the answer", header: undecide, want: ""},

		{name: "changed after the first part", answer: change, want: "first second"},
		{name: "changed by the gateway itself after the first part", answer: func(s *models.InspectionState, request, _ releasePayload) {
			s.Amend(in, func() { request["limit"] = "1" })
		}, want: "first second"},
		{name: "changed by the gateway itself, then by another", answer: both(func(s *models.InspectionState, request, _ releasePayload) {
			s.Amend(in, func() { request["limit"] = "1" })
		}, change), want: "first"},
		{name: "changed by the gateway itself to what cannot be encoded", answer: spoil, want: "first"},
		{name: "new receipt, not decided", answer: undecide, want: "first"},
		{name: "new receipt of another request, not decided", answer: both(change, undecide), want: "first"},
		{name: "refreshed for another request, not decided", answer: both(change, func(s *models.InspectionState, request, _ releasePayload) { s.RefreshComplete(in, request) }), want: "first"},
		{name: "refreshed for the same request", answer: func(s *models.InspectionState, request, _ releasePayload) { s.RefreshComplete(in, request) }, want: "first second"},
		{name: "new receipt of another request, decided", answer: both(change, decide), want: "first second"},
		{name: "new receipt of another request, decided, and changed again", answer: both(change, decide, func(_ *models.InspectionState, request, _ releasePayload) { request["text"] = "third" }), want: "first"},
		{name: "decided for another request than the receipt's", answer: func(s *models.InspectionState, _, _ releasePayload) { s.Decide(in, releasePayload{"text": "other"}) }, want: "first"},
		{name: "new receipt of the same request, decided", answer: decide, want: "first second"},
		{name: "another policy revision, decided again", answer: func(s *models.InspectionState, request, _ releasePayload) {
			s.SetPolicyRevision(in, "second")
			s.Decide(in, request)
		}, want: "first second"},
		{name: "another policy revision, decided for a changed request", answer: both(change, func(s *models.InspectionState, request, _ releasePayload) {
			s.SetPolicyRevision(in, "second")
			s.Decide(in, request)
		}), want: "first"},
		{name: "another policy revision", answer: func(s *models.InspectionState, _, _ releasePayload) { s.SetPolicyRevision(in, "second") }, want: "first"},
		{name: "answer required", answer: func(s *models.InspectionState, _, _ releasePayload) { s.Require(out) }, want: "first"},
		{name: "checked answer changed", output: true, answer: func(s *models.InspectionState, _, answer releasePayload) { answer["text"] = "other" }, want: "first"},
		{name: "request required late, and changed", optional: true, answer: both(change, func(s *models.InspectionState, _, _ releasePayload) { s.Require(in) }), want: "first"},
		{name: "request required late, not decided", optional: true, answer: both(undecide, func(s *models.InspectionState, _, _ releasePayload) { s.Require(in) }), want: "first"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			state, request := newReleaseState(!tc.optional)
			answer := releasePayload{"text": "said"}
			if tc.output {
				state.Require(out)
				state.Complete(out, answer)
				state.Decide(out, answer)
			}
			run := func(do step) {
				if do != nil {
					do(state, request, answer)
				}
			}
			dst := httptest.NewRecorder()
			guard, w := newInspectionWriter(dst, state)
			run(tc.first)
			w.WriteHeader(http.StatusOK)
			w.(http.Flusher).Flush()
			run(tc.header)
			fmt.Fprint(w, "first")
			w.(http.Flusher).Flush()
			run(tc.answer)
			fmt.Fprint(w, " second")
			guard.finish()
			got := dst.Body.String()
			if strings.HasSuffix(tc.want, "_unsupported") {
				if dst.Code != http.StatusForbidden || !strings.Contains(got, `"`+tc.want+`"`) || strings.Contains(got, "first") {
					t.Fatalf("HTTP %d %s, want 403 %s and nothing of the answer", dst.Code, got, tc.want)
				}
				return
			}
			if got != tc.want || dst.Code != http.StatusOK {
				t.Fatalf("HTTP %d %q, want %q", dst.Code, got, tc.want)
			}
		})
	}
}

// A write of nothing is no part of the answer, so the request is still compared after it.
func TestInspectionWriter_ComparesTheRequestAfterAnEmptyWrite(t *testing.T) {
	state, request := newReleaseState(true)
	dst := httptest.NewRecorder()
	guard, w := newInspectionWriter(dst, state)
	_, _ = w.Write(nil)
	request["text"] = "other"
	fmt.Fprint(w, "first")
	guard.finish()
	if got := dst.Body.String(); got != "" {
		t.Fatalf("%q went out, want nothing of the answer", got)
	}
}

// An early answer (103) holds nothing of the answer, so the request is still compared after it.
func TestInspectionWriter_ComparesTheRequestAfterAnEarlyAnswer(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(dst http.ResponseWriter, _ *http.Request) {
		state, request := newReleaseState(true)
		guard, w := newInspectionWriter(dst, state)
		w.WriteHeader(http.StatusEarlyHints)
		request["text"] = "other"
		w.WriteHeader(http.StatusOK)
		fmt.Fprint(w, "first")
		guard.finish()
	}))
	defer srv.Close()
	resp, err := http.Get(srv.URL)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(resp.Body)
	if resp.StatusCode != http.StatusForbidden || !strings.Contains(string(body), "input_guardrail_unsupported") {
		t.Fatalf("HTTP %d %s, want the refusal", resp.StatusCode, body)
	}
}

func newReleaseState(required bool) (*models.InspectionState, releasePayload) {
	state := models.NewInspectionState(textInspection("test.once"))
	state.BindPrincipal("org", "key")
	request := releasePayload{"text": "asked"}
	if required {
		state.Require(models.InspectionInput)
	}
	state.SetPolicyRevision(models.InspectionInput, "first")
	state.Complete(models.InspectionInput, request)
	state.Decide(models.InspectionInput, request)
	return state, request
}

// countedRequest counts how often it is encoded, which each comparison does once.
type countedRequest struct{ encoded *int }

func (c countedRequest) MarshalJSON() ([]byte, error) {
	*c.encoded++
	return []byte(`"asked"`), nil
}

// However many writes an answer goes out in, as a stream does or a held one when it is released.
func TestInspectionWriter_ComparesTheRequestAFixedNumberOfTimes(t *testing.T) {
	comparisons := func(writes int, flush bool) int {
		encoded := 0
		state := models.NewInspectionState(textInspection("test.once"))
		state.BindPrincipal("org", "key")
		state.Require(models.InspectionInput)
		request := countedRequest{&encoded}
		state.Complete(models.InspectionInput, request)
		state.Decide(models.InspectionInput, request)
		dst := httptest.NewRecorder()
		guard, w := newInspectionWriter(dst, state)
		encoded = 0
		w.WriteHeader(http.StatusOK)
		w.(http.Flusher).Flush()
		for range writes {
			fmt.Fprint(w, "part ")
			if flush {
				w.(http.Flusher).Flush()
			}
		}
		w.(http.Flusher).Flush()
		guard.finish()
		if got := strings.Count(dst.Body.String(), "part "); got != writes {
			t.Fatalf("%d of %d parts went out", got, writes)
		}
		return encoded
	}
	for _, writes := range []int{1, 17, 140} {
		for _, flush := range []bool{true, false} {
			if got := comparisons(writes, flush); got != 3 {
				t.Errorf("%d writes, flushed each: %v: %d comparisons, want 3: header, flush and first part", writes, flush, got)
			}
		}
	}
}
