package cache

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A cache outside the gateway's memory keeps an answer as JSON. It still knows then that
// the last call of an answer that ended at its limit was whole, and no client sees that.
func TestAStoredAnswerKnowsThatItsCallsAreWhole(t *testing.T) {
	for _, tc := range []struct {
		finish      string
		whole, want bool
	}{{"length", true, true}, {"length", false, false}, {"tool_calls", true, false}} { // only the limit asks for it
		resp := &models.ChatCompletionResponse{CallsWhole: tc.whole, Choices: []models.Choice{{FinishReason: tc.finish}}}
		stored, err := json.Marshal(withCarriage(resp, models.RouteMessages, nil))
		if err != nil {
			t.Fatal(err)
		}
		var read models.ChatCompletionResponse
		if err := json.Unmarshal(stored, &read); err != nil {
			t.Fatal(err)
		}
		rc := &models.RequestContext{Request: &models.ChatCompletionRequest{Model: "m"}}
		served := restoreCarriage(rc, &read)
		answer, err := json.Marshal(served)
		if err != nil {
			t.Fatal(err)
		}
		if served.CallsWhole != tc.want || rc.ChatRoute != models.RouteMessages || strings.Contains(string(answer), "whole") {
			t.Errorf("%s, whole %t: read as %t on the route %q: %s", tc.finish, tc.whole, served.CallsWhole, rc.ChatRoute, answer)
		}
	}
}
