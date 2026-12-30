package trajectdbexporter

import (
	"bufio"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/future-agi/future-agi/fi-collector/pkg/tdbwriter"
)

// A hostile customer attribute must remain an attribute and can never change
// the authenticated project column at the TrajectDB wire boundary.
func TestHostileProjectIDAttributeCannotRedirectWrittenSpan(t *testing.T) {
	traces := buildOTLPSpan()
	span := traces.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0)
	span.Attributes().PutStr("project_id", "victim-project")
	rows, err := Convert(traces)
	if err != nil {
		t.Fatal(err)
	}
	var body []byte
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var err error
		body, err = bufio.NewReader(r.Body).ReadBytes('\n')
		if err != nil {
			t.Fatalf("read insert body: %v", err)
		}
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte("OK 1\n"))
	}))
	defer srv.Close()
	writer, err := tdbwriter.New(tdbwriter.Config{URL: srv.URL, DeadLetterFile: t.TempDir() + "/dead.jsonl"})
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Close()
	if err := writer.Insert(context.Background(), rows); err != nil {
		t.Fatal(err)
	}
	var stored map[string]any
	if err := json.Unmarshal(body, &stored); err != nil {
		t.Fatal(err)
	}
	if got := stored["project_id"]; got != "11111111-1111-4111-8111-111111111111" {
		t.Fatalf("project_id redirected to %v", got)
	}
	attrs, ok := stored["attrs_string"].(map[string]any)
	if !ok || attrs["attr.project_id"] != "victim-project" {
		t.Fatalf("hostile attribute was not isolated: %s", strings.TrimSpace(string(body)))
	}
}
