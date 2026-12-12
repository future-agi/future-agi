package cache

import (
	"testing"
	"time"
)

func TestSemanticCache_DistinctiveIDTokensDoNotCollide(t *testing.T) {
	pClean := "Reply with exactly R3GR-CLEAN"
	pClean7 := "Reply with exactly R3GR-CLEAN7"
	pClean2 := "Reply with exactly R3GR-CLEAN2"

	vClean := Vectorize(pClean, 256)
	vClean7 := Vectorize(pClean7, 256)
	vClean2 := Vectorize(pClean2, 256)

	if sim := CosineSimilarity(vClean, vClean7); sim >= 0.85 {
		t.Fatalf("expected distinctive ID tokens to separate vectors, got cosine=%f", sim)
	}
	if sim := CosineSimilarity(vClean, vClean2); sim >= 0.85 {
		t.Fatalf("expected distinctive ID tokens to separate vectors, got cosine=%f", sim)
	}

	// Default store (0.95 threshold) must miss on differing IDs.
	s := NewSemanticStore(0, 256, 100)
	s.SetWithText(NoOrgScope, "k-clean", pClean, vClean, "openai/gpt-4o-mini", testResponse("R3GR-CLEAN"), 5*time.Minute)

	if hit := s.Search(NoOrgScope, vClean7, "openai/gpt-4o-mini"); hit != nil {
		t.Fatalf("expected vector Search miss for R3GR-CLEAN7, got hit sim=%f", hit.Similarity)
	}
	if hit := s.SearchWithText(NoOrgScope, pClean7, vClean7, "openai/gpt-4o-mini"); hit != nil {
		t.Fatalf("expected SearchWithText miss for R3GR-CLEAN7, got hit sim=%f", hit.Similarity)
	}

	// Even with a low threshold, SearchWithText must refuse mismatched entity signatures.
	permissive := NewSemanticStore(0.50, 256, 100)
	permissive.SetWithText(NoOrgScope, "k-clean", pClean, vClean, "openai/gpt-4o-mini", testResponse("R3GR-CLEAN"), 5*time.Minute)
	if hit := permissive.SearchWithText(NoOrgScope, pClean7, vClean7, "openai/gpt-4o-mini"); hit != nil {
		t.Fatalf("expected SearchWithText entity guard to block R3GR-CLEAN7 even at 0.50 threshold, got hit sim=%f", hit.Similarity)
	}

	// Same prompt (or same IDs with minor punctuation difference) still hits.
	if hit := s.SearchWithText(NoOrgScope, "Reply with exactly R3GR-CLEAN.", Vectorize("Reply with exactly R3GR-CLEAN.", 256), "openai/gpt-4o-mini"); hit == nil {
		t.Fatal("expected hit for identical ID with punctuation difference")
	}
}
