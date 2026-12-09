package server

import (
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"reflect"
	"sort"
	"strings"
	"testing"
)

// reloadRedactForms are the URL credential forms models.RedactCredentials
// removes, each written as an otel.endpoint with no host, so config.Load
// refuses it with an error that quotes the whole URL. Every SYNTH value is a
// credential; keep is a part of the URL that is not secret and must survive.
var reloadRedactForms = []adminRedactForm{
	{"user and password", "https://svc:SYNTHRLPASS@/v1/traces", "/v1/traces"},
	{"user-only token", "https://SYNTHRLTOKEN@/v1/traces", "/v1/traces"},
	{"key in the query", "https:///v1/traces?key=SYNTHRLKEY", "/v1/traces"},
	{"sig beside a harmless param", "https:///v1/traces?alt=sse&sig=SYNTHRLSIG", "alt=sse"},
	{"api_key in the query", "https:///v1/traces?api_key=SYNTHRLAPIKEY", "/v1/traces"},
	{"access_token in the query", "https:///v1/traces?access_token=SYNTHRLACCESSTOKEN", "/v1/traces"},
	{"a bad escape in the query", "https:///v1/traces?key=SYNTHRLKEY%zz", "/v1/traces"},
}

// TestReloadValidationErrorRedactsEndpointURL: POST /-/reload, through the
// router, with a config file whose OTLP exporter endpoint holds a credential
// and fails validation. The answer is still 400 validation_failed with one
// error naming otel.endpoint and the rest of the URL, but no credential.
func TestReloadValidationErrorRedactsEndpointURL(t *testing.T) {
	for _, form := range reloadRedactForms {
		t.Run(form.name, func(t *testing.T) {
			srv := r7RotServer(t, "http://127.0.0.1:9", 0, nil)
			srv.configPath = filepath.Join(t.TempDir(), "gateway.yaml")
			yaml := "otel:\n  enabled: true\n  exporter: otlp\n  endpoint: \"" + form.url + "\"\n"
			if err := os.WriteFile(srv.configPath, []byte(yaml), 0o600); err != nil {
				t.Fatal(err)
			}
			before := srv.cfg

			w := r7RotDo(srv, http.MethodPost, "/-/reload", "", r7RotAdmin)
			body := w.Body.String()
			if w.Code != http.StatusBadRequest {
				t.Fatalf("reload status = %d, want 400:\n%s", w.Code, body)
			}
			if ct := w.Header().Get("Content-Type"); ct != "application/json" {
				t.Errorf("Content-Type = %q, want application/json", ct)
			}
			var answer map[string]any
			if err := json.Unmarshal(w.Body.Bytes(), &answer); err != nil {
				t.Fatalf("answer is not JSON: %v\n%s", err, body)
			}
			if keys := reloadAnswerKeys(answer); !reflect.DeepEqual(keys, []string{"errors", "status"}) {
				t.Errorf("answer keys = %v, want [errors status]:\n%s", keys, body)
			}
			if answer["status"] != "validation_failed" {
				t.Errorf("status = %v, want validation_failed:\n%s", answer["status"], body)
			}
			errs, _ := answer["errors"].([]any)
			if len(errs) != 1 {
				t.Fatalf("errors = %v, want one:\n%s", answer["errors"], body)
			}
			msg, _ := errs[0].(string)
			if !strings.Contains(msg, "otel.endpoint") || !strings.Contains(msg, form.keep) {
				t.Errorf("error %q lost otel.endpoint or %q", msg, form.keep)
			}
			assertNoSynth(t, "reload answer", body)
			if srv.cfg != before {
				t.Error("a refused reload replaced the live config")
			}
		})
	}
}

func reloadAnswerKeys(m map[string]any) []string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	return keys
}
