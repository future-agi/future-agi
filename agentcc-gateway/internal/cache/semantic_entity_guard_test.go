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

func TestSemanticCache_LegacyUnguardedEntryFailsClosedOnSearchWithText(t *testing.T) {
	s := NewSemanticStore(0.50, 256, 100)
	prompt := "What is the capital of France?"
	vec := Vectorize(prompt, 256)

	// Entry written via unguarded Set has no entity guard token.
	s.Set(NoOrgScope, "k-legacy", vec, "openai/gpt-4o-mini", testResponse("legacy-paris"), 5*time.Minute)

	// Text-aware lookup must fail closed (miss) even when prompt has no IDs and cosine == 1.0.
	if hit := s.SearchWithText(NoOrgScope, prompt, vec, "openai/gpt-4o-mini"); hit != nil {
		t.Fatalf("expected legacy unguarded entry to fail closed on SearchWithText, got hit id=%s", hit.Response.ID)
	}

	// Entry written via SetWithText hits normally.
	s.SetWithText(NoOrgScope, "k-guarded", prompt, vec, "openai/gpt-4o-mini", testResponse("guarded-paris"), 5*time.Minute)
	hit := s.SearchWithText(NoOrgScope, prompt, vec, "openai/gpt-4o-mini")
	if hit == nil || hit.Response.ID != "resp-guarded-paris" {
		t.Fatalf("expected guarded entry hit, got %+v", hit)
	}
}

func TestSemanticCache_UserAndInvoiceIdentifiersDoNotCollide(t *testing.T) {
	s := NewSemanticStore(0.50, 256, 100)
	pairs := [][2]string{
		{
			"Summarize the billing history and recent activity for account user_123 in full detail",
			"Summarize the billing history and recent activity for account user_456 in full detail",
		},
		{
			"Provide the payment status for invoice INV-1001 on the enterprise account",
			"Provide the payment status for invoice INV-1002 on the enterprise account",
		},
		{
			"Show profile preferences for customer user_alice right now",
			"Show profile preferences for customer user_bob right now",
		},
	}
	for i, pair := range pairs {
		vec := Vectorize(pair[0], 256)
		s.SetWithText(NoOrgScope, "k-"+string(rune('a'+i)), pair[0], vec, "gpt-4o", testResponse("first"), 5*time.Minute)
		// Even with an identical vector (cosine 1.0), differing identifiers must miss.
		if hit := s.SearchWithText(NoOrgScope, pair[1], vec, "gpt-4o"); hit != nil {
			t.Fatalf("pair %d: expected miss for differing identifier (%q vs %q), got hit %+v", i, pair[0], pair[1], hit)
		}
		// Identical identifier with minor phrasing/punctuation change still hits.
		if hit := s.SearchWithText(NoOrgScope, pair[0]+".", Vectorize(pair[0]+".", 256), "gpt-4o"); hit == nil {
			t.Fatalf("pair %d: expected hit for same identifier prompt %q", i, pair[0])
		}
	}
}
