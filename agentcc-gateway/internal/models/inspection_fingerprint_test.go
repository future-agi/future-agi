package models

import "testing"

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
