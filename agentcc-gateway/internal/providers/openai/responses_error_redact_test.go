package openai

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestResponsesChatErrorsRedactCredentialsAndKeepCode(t *testing.T) {
	const (
		host   = "api.provider.invalid"
		urlKey = "SYNTHURLKEY917RESP"
		bearer = "SYNTHBEARER917RESP"
		skKey  = "sk-proj-SYNTHRESP9170001"
		msg    = "insufficient_quota calling https://" + host + "/v1/responses?alt=sse&key=" + urlKey + " with Authorization: Bearer " + bearer + " and key " + skKey
	)

	checkErr := func(t *testing.T, err error) {
		t.Helper()
		var apiErr *models.APIError
		if !errors.As(err, &apiErr) {
			t.Fatalf("error = %T (%v), want *models.APIError", err, err)
		}
		for _, secret := range []string{urlKey, bearer, skKey} {
			if strings.Contains(apiErr.Message, secret) {
				t.Errorf("Message leaked %q: %q", secret, apiErr.Message)
			}
		}
		if !strings.Contains(apiErr.Message, host+"/v1/responses") {
			t.Errorf("Message lost diagnostic URL context: %q", apiErr.Message)
		}
		if !strings.Contains(apiErr.Message, "insufficient_quota") {
			t.Errorf("Message lost error code text: %q", apiErr.Message)
		}
		if strings.Contains(apiErr.Message, "REDACTEDREDACTED") {
			t.Errorf("Message contains repeated placeholder: %q", apiErr.Message)
		}
	}

	t.Run("non_stream_failed_200", func(t *testing.T) {
		body, err := json.Marshal(map[string]any{
			"id":     "resp_fail_917",
			"object": "response",
			"status": "failed",
			"model":  "gpt-5.6-terra",
			"error": map[string]any{
				"code":    "insufficient_quota",
				"message": msg,
			},
		})
		if err != nil {
			t.Fatal(err)
		}
		ts := fakeOpenAI(t, func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write(body)
		})
		defer ts.Close()

		p := newTestProvider(t, ts.URL)
		_, callErr := p.ChatCompletionViaResponses(context.Background(), toolTurnRequest("gpt-5.6-terra"))
		checkErr(t, callErr)
	})

	t.Run("stream_response_failed", func(t *testing.T) {
		failedEv, err := json.Marshal(map[string]any{
			"type": "response.failed",
			"response": map[string]any{
				"id":     "resp_fail_917",
				"status": "failed",
				"model":  "gpt-5.6-terra",
				"error": map[string]any{
					"code":    "insufficient_quota",
					"message": msg,
				},
			},
		})
		if err != nil {
			t.Fatal(err)
		}
		ts := fakeOpenAI(t, func(w http.ResponseWriter, r *http.Request) {
			sse(w,
				`{"type":"response.created","response":{"id":"resp_fail_917","status":"in_progress","model":"gpt-5.6-terra","output":[]}}`,
				string(failedEv))
		})
		defer ts.Close()

		p := newTestProvider(t, ts.URL)
		_, callErr := collect(p.StreamChatCompletionViaResponses(context.Background(), toolTurnRequest("gpt-5.6-terra")))
		checkErr(t, callErr)
	})

	t.Run("stream_error_event", func(t *testing.T) {
		errEv, err := json.Marshal(map[string]any{
			"type":    "error",
			"code":    "insufficient_quota",
			"message": msg,
		})
		if err != nil {
			t.Fatal(err)
		}
		ts := fakeOpenAI(t, func(w http.ResponseWriter, r *http.Request) {
			sse(w, string(errEv))
		})
		defer ts.Close()

		p := newTestProvider(t, ts.URL)
		_, callErr := collect(p.StreamChatCompletionViaResponses(context.Background(), toolTurnRequest("gpt-5.6-terra")))
		checkErr(t, callErr)
	})
}
