package server

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/providers/bedrock"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

// settingAfter is what becomes of a setting, all that the first form of req adds, after err
// of a try that another one follows: whether the earlier form goes out at once, and whether
// the request's next try, and another request of the organization, still have it.
func settingAfter(t *testing.T, p providers.Provider, documented bool, req models.ChatCompletionRequest, err error) (atOnce, nextTry, others bool) {
	t.Helper()
	retries := routing.NewRetryer(config.RetryConfig{Enabled: true, MaxRetries: 1, OnStatusCodes: []int{500}})
	return settingAfterTry(t, retries.TryContext(t.Context(), 0), p, documented, req, err)
}

func settingAfterTry(t *testing.T, ctx context.Context, p providers.Provider, documented bool, req models.ChatCompletionRequest, err error) (atOnce, nextTry, others bool) {
	t.Helper()
	f := newFormsFor(t)
	f.handlers.schemas.documented = func(providers.Provider) bool { return documented }
	has := func(rc *models.RequestContext) attemptForms {
		own := req
		rc.Provider, rc.Model, rc.Request = p.ID(), req.Model, &own
		return f.handlers.formsOf(t.Context(), rc, p, &own)
	}
	forms := has(f.rc)
	if forms.earlier == nil || forms.first.Request.SettingsAsBefore != 0 {
		t.Fatal("the request has no second form")
	}
	atOnce = f.handlers.sendsEarlier(ctx, f.rc, forms, err)
	other := models.AcquireRequestContext()
	defer other.Release()
	other.Metadata["org_id"] = "a"
	return atOnce, has(f.rc).first.Request.SettingsAsBefore == 0, has(other).first.Request.SettingsAsBefore == 0
}

func saidStatus(status int) error { return &models.APIError{Status: status, ProviderStatus: status} }

// What says nothing about a setting does not take it from the next try: a limit, an
// overload, a failure of the vendor's own server, and a lack of time for one that needs
// none.
func TestASettingStaysAfterWhatSaysNothingAboutIt(t *testing.T) {
	p, err := anthropic.New("own", config.ProviderConfig{BaseURL: "http://127.0.0.1:1", APIKey: "test-key"})
	if err != nil {
		t.Fatal(err)
	}
	req := models.ChatCompletionRequest{Model: "claude-sonnet-5", Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
		Extra: map[string]json.RawMessage{"reasoning_effort": json.RawMessage(`"low"`)}}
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

// Claude keeps another cache for each effort, so the next try after a limit has the same
// one. An effort above the model's own can be why an answer did not come in time, and then
// the others go without it for a while. One below it cannot.
func TestAnEffortStaysAfterALimit(t *testing.T) {
	p, err := anthropic.New("own", config.ProviderConfig{BaseURL: "http://127.0.0.1:1", APIKey: "test-key"})
	if err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name, effort               string
		err                        error
		atOnce, nextTry, othersToo bool
	}{
		{"a limit", "max", saidStatus(http.StatusTooManyRequests), false, true, true},
		{"an overload", "max", saidStatus(statusOverloaded), false, true, true},
		{"a failure of the vendor", "max", saidStatus(http.StatusInternalServerError), false, true, true},
		{"too slow with more effort", "max", context.DeadlineExceeded, false, false, false},
		{"too slow with less effort", "low", context.DeadlineExceeded, false, true, true},
		{"a refusal", "low", saidStatus(http.StatusBadRequest), true, false, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := models.ChatCompletionRequest{Model: "claude-sonnet-5", Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
				Extra: map[string]json.RawMessage{"reasoning_effort": json.RawMessage(`"` + tc.effort + `"`)}}
			atOnce, nextTry, others := settingAfter(t, p, true, req, tc.err)
			if atOnce != tc.atOnce || nextTry != tc.nextTry || others != tc.othersToo {
				t.Errorf("once more without it at once: %t, want %t; the next try has it: %t, want %t; others have it: %t, want %t", atOnce, tc.atOnce, nextTry, tc.nextTry, others, tc.othersToo)
			}
		})
	}
}

// After the last try nobody is asked again, so a server that fails gets the request once more
// without the setting. A limit or an overload is not asked twice.
func TestTheLastTryAfterAFailureIsWithoutTheSetting(t *testing.T) {
	p, err := anthropic.New("own", config.ProviderConfig{BaseURL: "http://127.0.0.1:1", APIKey: "test-key"})
	if err != nil {
		t.Fatal(err)
	}
	req := models.ChatCompletionRequest{Model: "claude-sonnet-5", Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
		Extra: map[string]json.RawMessage{"reasoning_effort": json.RawMessage(`"low"`)}}
	for status, want := range map[int]bool{500: true, 502: true, 429: false, 503: false, 529: false} {
		if atOnce, _, others := settingAfterTry(t, t.Context(), p, true, req, saidStatus(status)); atOnce != want || !others {
			t.Errorf("%d: once more without it = %t, want %t; others have it = %t", status, atOnce, want, others)
		}
	}
}

// Amazon's own server is one whose pages have the settings, though not the schemas: after a
// failure of it the next try has the marks, and at any other address it goes out without.
func TestMarksStayAfterAFailureOfAmazon(t *testing.T) {
	req := models.ChatCompletionRequest{Model: "us.anthropic.claude-opus-5-6", Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`), CacheMarks: []models.CacheMark{{End: true}}}}}
	for url, amazon := range map[string]bool{"https://bedrock-runtime.us-east-1.amazonaws.com": true, "https://bedrock.example.test": false} {
		p, err := bedrock.New("aws", config.ProviderConfig{BaseURL: url, AWSRegion: "us-east-1", AWSAccessKeyID: "test-id", AWSSecretAccessKey: "test-secret"})
		if err != nil {
			t.Fatal(err)
		}
		for _, failure := range []error{saidStatus(http.StatusInternalServerError), errors.New("connection reset")} {
			if _, nextTry, others := settingAfter(t, p, false, req, failure); nextTry != amazon || !others {
				t.Errorf("%s, %v: the next try has the marks = %t, other requests = %t", url, failure, nextTry, others)
			}
		}
	}
}

// A server that fails with the schema of an answer does not take the marks beside it along.
func TestAFailureBesideMarksIsAboutTheSchema(t *testing.T) {
	f := newFormsFor(t)
	req := &models.ChatCompletionRequest{Model: "claude-opus-5-6", Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`), CacheMarks: []models.CacheMark{{End: true}}}}}
	earlier := models.SentForm{Request: models.WithoutAddedParts(req)}
	forms := attemptForms{first: models.SentForm{Request: req}, earlier: &earlier, asked: schemaSent{model: req.Model, tools: true}, schema: true, settings: models.AddsMarks}
	f.handlers.noteEarlierForm(f.rc, forms, saidStatus(http.StatusInternalServerError), nil)
	if _, kept := f.handlers.schemas.kept[forms.asked]; !kept || len(f.handlers.schemas.kept) != 1 {
		t.Errorf("after a 500 this is remembered: %+v", f.handlers.schemas.kept)
	}
}
