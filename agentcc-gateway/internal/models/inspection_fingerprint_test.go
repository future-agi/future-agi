package models

import (
	"encoding/json"
	"testing"
)

type countingPayload struct {
	Text  string
	calls int
}

func (p *countingPayload) MarshalJSON() ([]byte, error) {
	p.calls++
	return json.Marshal(struct {
		Text string `json:"text"`
	}{Text: p.Text})
}

func TestInspectionFingerprintStreamingSemantics(t *testing.T) {
	s := supportedInspection()

	// Untyped nil, typed nil pointer, and unencodable values are rejected.
	var nilReq *ChatCompletionRequest
	for _, bad := range []any{nil, nilReq, make(chan int)} {
		if _, ok := s.fingerprint(InspectionInput, bad); ok {
			t.Fatalf("fingerprint unexpectedly accepted %T", bad)
		}
	}

	// Literal string "null" encodes as "\"null\"\n" (7 bytes) and must be accepted.
	if _, ok := s.fingerprint(InspectionInput, "null"); !ok {
		t.Fatal(`fingerprint rejected literal string "null"`)
	}

	// Domain separation: distinct operations or stages yield distinct digests.
	payload := map[string]any{"model": "gpt-4o", "text": "hello"}
	inDigest, ok := s.fingerprint(InspectionInput, payload)
	if !ok {
		t.Fatal("input fingerprint failed")
	}
	outDigest, ok := s.fingerprint(InspectionOutput, payload)
	if !ok {
		t.Fatal("output fingerprint failed")
	}
	if inDigest == outDigest {
		t.Fatal("input and output stages produced identical fingerprint")
	}

	other := NewInspectionState(InspectionContract{
		Operation: "test.responses",
		Input:     InspectionSupported,
		Output:    InspectionSupported,
	})
	otherDigest, ok := other.fingerprint(InspectionInput, payload)
	if !ok {
		t.Fatal("other operation fingerprint failed")
	}
	if inDigest == otherDigest {
		t.Fatal("distinct operations produced identical fingerprint")
	}

	// Any mutation after Complete invalidates IsComplete.
	s.Complete(InspectionInput, payload)
	if !s.IsComplete(InspectionInput, payload) {
		t.Fatal("unchanged payload was not complete")
	}
	payload["text"] = "mutated"
	if s.IsComplete(InspectionInput, payload) {
		t.Fatal("mutated payload remained complete")
	}
}

func TestInspectionRefreshCompleteSinglePass(t *testing.T) {
	s := supportedInspection()
	s.Require(InspectionInput)
	p := &countingPayload{Text: "hello"}

	s.Complete(InspectionInput, p)
	s.Decide(InspectionInput, p)
	if !s.IsDecided(InspectionInput, p) {
		t.Fatal("expected payload to be decided")
	}

	// Unchanged payload: RefreshComplete fingerprints once and keeps the decision.
	before := p.calls
	s.RefreshComplete(InspectionInput, p)
	if got := p.calls - before; got != 1 {
		t.Fatalf("unchanged RefreshComplete marshaled %d times, want 1", got)
	}
	if !s.IsDecided(InspectionInput, p) {
		t.Fatal("unchanged RefreshComplete cleared existing decision")
	}

	// Mutated payload: RefreshComplete fingerprints once, updates the receipt,
	// and invalidates the stale decision.
	p.Text = "rewritten"
	before = p.calls
	s.RefreshComplete(InspectionInput, p)
	if got := p.calls - before; got != 1 {
		t.Fatalf("mutated RefreshComplete marshaled %d times, want 1", got)
	}
	if s.IsDecided(InspectionInput, p) {
		t.Fatal("mutated RefreshComplete retained stale decision")
	}
	if !s.IsComplete(InspectionInput, p) {
		t.Fatal("mutated RefreshComplete did not update receipt")
	}
}
