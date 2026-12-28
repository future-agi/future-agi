package server

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// A schema that is left out at once is in no hold, no estimate and no limit for a call.
func TestASchemaThatIsNotSentIsNotPaid(t *testing.T) {
	long := `{"type":"object","properties":{"` + strings.Repeat("x", 25_000) + `":{"type":"string"}},"required":[],"additionalProperties":false}`
	body := func(format string) string {
		return fmt.Sprintf(`{"model":%q,"max_tokens":256,"messages":[{"role":"user","content":"hi"}]%s}`, limitModel, format)
	}
	withSchema := body(`,"output_config":{"format":{"type":"json_schema","schema":` + long + `}}`)
	for name, limit := range map[string]map[string]string{"the balance": nil, "the most per call": {"x-agentcc-max-cost-usd": "0.68"}} {
		var held [2]int64
		for i, sent := range []string{body(""), withSchema} {
			g := newCappedLimitGateway(t, managedOptIn())
			balance := int64(6_000)
			if limit != nil {
				balance = plentyMicros
			}
			g.grant(t, "org-m", balance)
			g.srv.handlers.hookObserver = func(hook, _ string, _ *models.RequestContext) {
				if hook == hookRewriteUpstream {
					held[i] = g.account(t, "org-m").HeldMicros
				}
			}
			headers := map[string]string{"anthropic-version": "2023-06-01"}
			for name, value := range limit {
				headers[name] = value
			}
			w := g.send("/v1/messages", sent, headers)
			if w.Code != http.StatusOK || strings.Contains(w.Header().Get("x-agentcc-translation-drops"), models.AnswerSchemaPart) != (i == 1) {
				t.Fatalf("%s: status %d, named %q: %.300s", name, w.Code, w.Header().Get("x-agentcc-translation-drops"), w.Body)
			}
		}
		if held[0] == 0 || held[1] != held[0] {
			t.Errorf("%s: %d is held with the schema that stays behind, and %d without one", name, held[1], held[0])
		}
	}
}

// A fallback is held before its attempt is on record. What goes out to it is in the hold,
// also when the first model takes none of it.
func TestWhatAFallbackIsSentIsHeld(t *testing.T) {
	f := newFormsFor(t)
	f.handlers.tellsFirstForm(t.Context(), f.rc)
	for _, tc := range []struct {
		first, fallback string
		held            bool
	}{
		{"llama-3.3-70b-versatile", "gpt-4o", true},
		{"llama-3.3-70b-versatile", "llama-3.3-70b-versatile", false},
		{"gpt-4o", "gpt-4o", true},
	} {
		f.ask(t, f.rc, "own", true, true)
		f.rc.Model, f.rc.Request.Model = tc.first, tc.fallback
		f.registry.RegisterProvider("own", mustOpenAI(t), []string{tc.first, tc.fallback})
		held := f.rc.FirstForm("own", tc.fallback)
		if models.AnswerSchema(held.ResponseFormat) == nil || models.HasMedia(held.Messages[0]) != tc.held {
			t.Errorf("%s after %s: the picture is held = %t, or the schema, which both take, is not", tc.fallback, tc.first, !tc.held)
		}
	}
}

// A retry of a fallback asks the fallback's model, not the one that the request named.
func TestARetryOfAFallbackIsOneToo(t *testing.T) {
	rc := models.AcquireRequestContext()
	defer rc.Release()
	for _, tc := range []struct {
		kind models.AttemptKind
		want bool
	}{{models.AttemptPrimary, false}, {models.AttemptRetry, false}, {models.AttemptModelFallback, true}, {models.AttemptRetry, true}, {models.AttemptFailover, true}} {
		rc.AddAttempt(models.Attempt{Kind: tc.kind})
		if got := onFallbackModel(rc); got != tc.want {
			t.Errorf("after %s: %t", tc.kind, got)
		}
	}
}

// formsFor are the forms of a request with a schema or a picture in a tool result.
type formsFor struct {
	*Server
	rc *models.RequestContext
}

func newFormsFor(t *testing.T) formsFor {
	srv, _ := newCachedResponsesBridgeServer(t)
	srv.handlers.schemas.documented = func(providers.Provider) bool { return true }
	rc := models.AcquireRequestContext()
	t.Cleanup(rc.Release)
	rc.Provider, rc.Model = "own", "gpt-4o"
	rc.Metadata["org_id"] = "a"
	return formsFor{srv, rc}
}

func (f formsFor) ask(t *testing.T, rc *models.RequestContext, provider string, schema, picture bool) attemptForms {
	t.Helper()
	content := `[{"type":"text","text":"done"}]`
	if picture {
		content = `[{"type":"text","text":"done"},{"type":"image_url","image_url":{"url":"data:image/png;base64,` + pixel + `"}}]`
	}
	req := &models.ChatCompletionRequest{Model: "gpt-4o", TranslatedFrom: "google", Messages: []models.Message{{Role: "tool", ToolCallID: "c", Content: json.RawMessage(content)}}}
	if schema {
		req.ResponseFormat = &models.ResponseFormat{Type: "json_schema", JSONSchema: json.RawMessage(`{"schema":` + citySchema + `}`)}
	}
	rc.Provider, rc.Request = provider, req
	return f.handlers.formsOf(t.Context(), rc, mustOpenAI(t), req)
}

func sends(forms attemptForms) (schema, picture bool) {
	return models.AnswerSchema(forms.first.Request.ResponseFormat) != nil, models.HasMedia(forms.first.Request.Messages[0])
}

// One time limit for what the gateway adds is enough: after it the request goes out as
// before at every provider. Another failure is about the one where it happened.
func TestAfterATimeOutTheWholeRequestGoesOutAsBefore(t *testing.T) {
	for _, tc := range []struct {
		status  int
		another bool
	}{{http.StatusGatewayTimeout, false}, {http.StatusBadRequest, true}} {
		f := newFormsFor(t)
		forms := f.ask(t, f.rc, "first", true, true)
		if schema, picture := sends(forms); !schema || !picture || forms.earlier == nil {
			t.Fatal("nothing was added at the first provider")
		}
		f.handlers.sendsEarlier(t.Context(), f.rc, forms, &models.APIError{Status: tc.status, ProviderStatus: tc.status})
		if schema, picture := sends(f.ask(t, f.rc, "second", true, true)); schema != tc.another || picture != tc.another {
			t.Errorf("after a %d the next provider gets the schema = %t, the picture = %t", tc.status, schema, picture)
		}
	}
}

// A provider's own 504 is about what was added when the request was answered without it.
// Else the provider can be in trouble with everything, and that passes.
func TestAPassingTimeOutIsForgottenSoon(t *testing.T) {
	gaveUp := &models.APIError{Status: http.StatusGatewayTimeout, ProviderStatus: http.StatusGatewayTimeout}
	for second, want := range map[error]time.Duration{nil: schemaKept, gaveUp: afterFailure, errors.New("broken"): afterFailure} {
		f := newFormsFor(t)
		forms := f.ask(t, f.rc, "own", true, true)
		if !f.handlers.sendsEarlier(t.Context(), f.rc, forms, gaveUp) || len(f.handlers.schemas.kept) != 0 {
			t.Fatal("the earlier form does not go out, or something is remembered before it was answered")
		}
		f.handlers.noteEarlierForm(f.rc, forms, gaveUp, second)
		for sent, kept := range f.handlers.schemas.kept {
			if left := time.Until(kept.until); left > want || left < want-time.Minute {
				t.Errorf("after %v: %+v is kept for %v, want %v", second, sent, left, want)
			}
		}
		if len(f.handlers.schemas.kept) != 2 {
			t.Errorf("after %v: %d entries, want the schema and the picture", second, len(f.handlers.schemas.kept))
		}
	}
}

// An answer that waited for the gateway's memory says nothing about what was added. So no
// later request goes out without it.
func TestAWaitForMemoryIsNotRememberedAsATimeOut(t *testing.T) {
	refused := &models.APIError{Status: http.StatusBadRequest, ProviderStatus: http.StatusBadRequest}
	for _, waited := range []bool{true, false} {
		ended := &models.APIError{Status: http.StatusGatewayTimeout, WaitedForMemory: waited}
		for name, end := range map[string]func(*Handlers, *models.RequestContext, attemptForms){
			"the first form": func(h *Handlers, rc *models.RequestContext, forms attemptForms) {
				h.sendsEarlier(t.Context(), rc, forms, ended)
			},
			"the earlier form": func(h *Handlers, rc *models.RequestContext, forms attemptForms) {
				h.noteEarlierForm(rc, forms, refused, ended)
			},
		} {
			f := newFormsFor(t)
			end(f.handlers, f.rc, f.ask(t, f.rc, "own", true, true))
			if remembered := len(f.handlers.schemas.kept) != 0; remembered == waited {
				t.Errorf("%s, waited = %t: remembered = %t", name, waited, remembered)
			}
		}
	}
}

// When only a picture was too slow, the schema beside the next one stays.
func TestASlowPictureDoesNotTakeTheSchemaAlong(t *testing.T) {
	f := newFormsFor(t)
	f.handlers.tookTooLong(f.ask(t, f.rc, "own", false, true), schemaKept)
	next := models.AcquireRequestContext()
	defer next.Release()
	next.Model, next.Metadata["org_id"] = "gpt-4o", "a"
	forms := f.ask(t, next, "own", true, true)
	if schema, picture := sends(forms); !schema || picture || !slices.Equal(forms.first.LeftOut, []string{models.ResultPicturesPart}) || forms.earlier == nil {
		t.Errorf("the schema is sent = %t, the picture = %t, named %v", schema, picture, forms.first.LeftOut)
	}
	if forms.earlier == nil {
		return
	}
	if schema, picture := sends(attemptForms{first: *forms.earlier}); schema || picture || len(forms.earlier.LeftOut) != 2 {
		t.Errorf("the earlier form has the schema = %t, the picture = %t, and names %v", schema, picture, forms.earlier.LeftOut)
	}
}

// An organization that sends a new schema each time does not make the others learn again,
// and what has run out goes first.
func TestOneOrganizationDoesNotEmptyTheMemory(t *testing.T) {
	of := func(org string, n int) schemaSent {
		return schemaSent{org: org, provider: "p", model: fmt.Sprint(n)}
	}
	var s sentSchemas
	s.refuse(of("a", 0), schemaKept, unlimited)
	s.refuse(of("b", -1), time.Nanosecond, unlimited)
	for i := range 3 * maxSchemasOfOne {
		s.refuse(of("b", i), schemaKept, unlimited)
	}
	if !s.refused(of("a", 0), unlimited) || !s.refused(of("b", 3*maxSchemasOfOne-1), unlimited) || s.refused(of("b", 0), unlimited) {
		t.Error("the wrong entries are left")
	}
	if len(s.kept) != maxSchemasOfOne+1 || s.of["a"] != 1 || s.of["b"] != maxSchemasOfOne {
		t.Errorf("%d entries, counted %v", len(s.kept), s.of)
	}
	for i := range maxSchemasKept - 2 { // the last ones take the places of b, which has the most
		s.refuse(of(fmt.Sprint("org", i), 0), schemaKept, unlimited)
	}
	if len(s.kept) != maxSchemasKept || !s.refused(of("a", 0), unlimited) || s.of["b"] != 1 {
		t.Errorf("%d entries, %d of b, or the only one of a is gone", len(s.kept), s.of["b"])
	}
	s.refuse(of("one more", 0), schemaKept, unlimited)
	if len(s.kept) != maxSchemasKept || !s.refused(of("one more", 0), unlimited) {
		t.Errorf("%d entries when each organization has one", len(s.kept))
	}
	total := 0
	for _, n := range s.of {
		total += n
	}
	if total != len(s.kept) {
		t.Errorf("%d are counted of %d", total, len(s.kept))
	}
}
