package openai

import (
	"encoding/json"
	"errors"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

// OpenAI has an error event's code and message at the top, Azure one level down.
func TestErrorEventInAResponsesStream(t *testing.T) {
	for _, tc := range []struct {
		event   string
		status  int
		code    string
		message string
	}{
		{`{"type":"error","code":"server_error","message":"It broke."}`, http.StatusBadGateway, "provider_502", "It broke."},
		{`{"type":"error","error":{"type":"too_many_requests","code":"no_capacity","message":"No capacity."}}`, http.StatusTooManyRequests, "no_capacity", "No capacity."},
		{`{"type":"error","error":{"type":"server_error","message":"It broke with secret-key-1."}}`, http.StatusBadGateway, "provider_502", "It broke with"},
	} {
		var ev responsesStreamEvent
		if err := json.Unmarshal([]byte(tc.event), &ev); err != nil {
			t.Fatal(err)
		}
		c := responsesStreamConverter{secrets: []string{"secret-key-1"}}
		_, err := c.convert(&ev)
		var apiErr *models.APIError
		if !errors.As(err, &apiErr) || !c.done {
			t.Fatalf("%s: err = %v, done = %t", tc.event, err, c.done)
		}
		if apiErr.Status != tc.status || apiErr.UpstreamStatus != tc.status || apiErr.Code != tc.code ||
			!strings.HasPrefix(apiErr.Message, tc.message) || strings.Contains(apiErr.Message, "secret-key-1") {
			t.Errorf("%s: %+v", tc.event, apiErr)
		}
		if !routing.MatchesFailoverStatus([]int{http.StatusBadGateway}, err) {
			t.Errorf("%s: a failover list with 502 does not move the request on", tc.event)
		}
	}
}

// The advice does not name an effort that the request was refused with.
func TestAdviceForARequestThatCannotGoOverResponses(t *testing.T) {
	for effort, advised := range map[string]bool{"": true, "high": true, "none": false} {
		req := &models.ChatCompletionRequest{}
		if effort != "" {
			req.Extra = map[string]json.RawMessage{"reasoning_effort": json.RawMessage(`"` + effort + `"`)}
		}
		if got := overResponsesRemedy(req, ToolsOnlyWithNone); strings.Contains(got, "reasoning_effort") != advised {
			t.Errorf("effort %q: %s", effort, got)
		}
	}
}
