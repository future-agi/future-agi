package models

import (
	"slices"
	"testing"
)

// A second answer that was asked for and does not come is named, on every route
// that gives one only.
func TestOneAnswerInsteadOfTwoIsNamed(t *testing.T) {
	one, two := 1, 2
	for route := range omittedParams {
		if route == RouteChat {
			continue // n is sent as it came
		}
		if !slices.Contains(OmittedParams(route, &ChatCompletionRequest{N: &two}), "n") || len(OmittedParams(route, &ChatCompletionRequest{N: &one})) != 0 {
			t.Errorf("%s: n of 1 and of 2 must be told apart", route)
		}
	}
}
