package models

import (
	"slices"
	"testing"
)

// A provider is sent the seeds that it takes, and the answer names any other.
func TestSeedIsSentOrNamed(t *testing.T) {
	for _, tc := range []struct {
		route ChatRoute
		seed  int
		sent  bool
	}{
		{RouteGemini, 0, true}, {RouteGemini, -7, true}, {RouteGemini, 1<<31 - 1, true}, {RouteGemini, 1 << 31, false},
		{RouteCohere, 0, true}, {RouteCohere, 1 << 40, true}, {RouteCohere, -7, false},
		{RouteMessages, 7, false},
	} {
		named := slices.Contains(OmittedParams(tc.route, &ChatCompletionRequest{Seed: &tc.seed}), "seed")
		if named == tc.sent {
			t.Errorf("%s, seed %d: named as left out = %v, want sent = %v", tc.route, tc.seed, named, tc.sent)
		}
	}
	if drops := OmittedParams(RouteGemini, &ChatCompletionRequest{}); len(drops) != 0 {
		t.Errorf("no seed: %v", drops)
	}
}

// A second answer is asked for by a chat client's n, which the gateway refuses
// for these providers, and by a Gemini client's candidateCount, which it names.
func TestMoreThanOneAnswerIsNamed(t *testing.T) {
	one, two := 1, 2
	for _, route := range []ChatRoute{RouteMessages, RouteMiniMax, RouteBedrock, RouteGemini, RouteCohere, RouteResponses} {
		if !slices.Contains(OmittedParams(route, &ChatCompletionRequest{N: &two}), "n") || len(OmittedParams(route, &ChatCompletionRequest{N: &one})) != 0 {
			t.Errorf("%s: n of 2 is named, n of 1 is not", route)
		}
	}
}

// The second form of an attempt has no seed, as before, and the answer names it.
func TestTheSecondFormHasNoSeed(t *testing.T) {
	seed := 7
	for route, takes := range map[ChatRoute]func(*ChatCompletionRequest) bool{RouteGemini: GeminiTakesSeed, RouteCohere: CohereTakesSeed} {
		req := &ChatCompletionRequest{Model: "some-model", Seed: &seed}
		before := WithoutAddedParts(req)
		if !takes(req) || AddsParts(route, req) != AddsSetting || len(OmittedParams(route, req)) != 0 {
			t.Errorf("%s: the seed is not sent, or not known to be new", route)
		}
		if takes(before) || AddsParts(route, before) != AddsNothing || !slices.Equal(OmittedParams(route, before), []string{"seed"}) {
			t.Errorf("%s: the second form has the seed, or does not name it", route)
		}
	}
	if req := (&ChatCompletionRequest{Model: "claude-haiku-4-5", Seed: &seed}); AddsParts(RouteMessages, req) != AddsNothing {
		t.Error("nothing is added for Claude")
	}
}
