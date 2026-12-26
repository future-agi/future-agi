package server

import (
	"encoding/json"
	"errors"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/cohere"
)

// settingAfter is what becomes of a setting, all that the first form of req adds, after err:
// whether the earlier form goes out at once, and whether the request's next try, and another
// request of the organization, still have it.
func settingAfter(t *testing.T, p providers.Provider, documented bool, req models.ChatCompletionRequest, err error) (atOnce, nextTry, others bool) {
	t.Helper()
	f := newFormsFor(t)
	f.handlers.schemas.documented = func(providers.Provider) bool { return documented }
	has := func(rc *models.RequestContext) attemptForms {
		own := req
		rc.Provider, rc.Model, rc.Request = p.ID(), req.Model, &own
		return f.handlers.formsOf(t.Context(), rc, p, &own)
	}
	forms := has(f.rc)
	if forms.earlier == nil || forms.first.Request.AsBefore {
		t.Fatal("the request has no second form")
	}
	atOnce = f.handlers.sendsEarlier(t.Context(), f.rc, forms, err)
	other := models.AcquireRequestContext()
	defer other.Release()
	other.Metadata["org_id"] = "a"
	return atOnce, !has(f.rc).first.Request.AsBefore, !has(other).first.Request.AsBefore
}

func saidStatus(status int) error { return &models.APIError{Status: status, ProviderStatus: status} }

// What says nothing about a setting does not take it from the next try: a limit, an
// overload, a failure of the vendor's own server, and a lack of time for one that needs
// none.
func TestASettingStaysAfterWhatSaysNothingAboutIt(t *testing.T) {
	p, err := cohere.New("own", config.ProviderConfig{BaseURL: "http://127.0.0.1:1", APIKey: "test-key"})
	if err != nil {
		t.Fatal(err)
	}
	seed := 7
	req := models.ChatCompletionRequest{Model: "command-a-03-2025", Seed: &seed, Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}}}
	for _, tc := range []struct {
		name            string
		err             error
		documented      bool
		atOnce, nextTry bool
	}{
		{"a limit", saidStatus(http.StatusTooManyRequests), false, false, true},
		{"no room", saidStatus(http.StatusServiceUnavailable), false, false, true},
		{"an overload", saidStatus(statusOverloaded), false, false, true},
		{"too slow", saidStatus(http.StatusGatewayTimeout), false, false, true},
		{"a failure of the vendor", saidStatus(http.StatusInternalServerError), true, false, true},
		{"a failure of an unknown server", saidStatus(http.StatusInternalServerError), false, true, false},
		{"no answer of the vendor", errors.New("connection reset"), true, false, true},
		{"no answer of an unknown server", errors.New("connection reset"), false, false, false},
		{"a refusal", saidStatus(http.StatusBadRequest), true, true, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			atOnce, nextTry, others := settingAfter(t, p, tc.documented, req, tc.err)
			if atOnce != tc.atOnce || nextTry != tc.nextTry || !others {
				t.Errorf("once more without it at once: %t, want %t; the next try has it: %t, want %t; others have it: %t", atOnce, tc.atOnce, nextTry, tc.nextTry, others)
			}
		})
	}
}
