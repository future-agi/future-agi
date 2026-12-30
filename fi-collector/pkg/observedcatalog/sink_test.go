package observedcatalog

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/internal/tdbtest"
	"github.com/twmb/franz-go/pkg/kgo"
)

func newTestSink(t *testing.T, cfg TrajectDBConfig) *TrajectDBSink {
	t.Helper()
	sink, err := NewTrajectDBSink(cfg)
	if err != nil {
		t.Fatal(err)
	}
	return sink
}

func TestSinkWritesKeysThenValuesWithItsKey(t *testing.T) {
	var tables []string
	server := tdbtest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer secret" || r.URL.Query().Get("database") != "catalog" {
			t.Errorf("request without the sink's key or database: %s", r.URL)
		}
		tables = append(tables, tdbtest.Table(r))
	}))
	defer server.Close()
	sink := newTestSink(t, TrajectDBConfig{URL: server.URL, Database: "catalog", APIKey: "secret"})
	if err := sink.Insert(context.Background(), testBatch(t)); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(tables, []string{"fi_observed_attribute_keys", "fi_observed_attribute_values"}) {
		t.Fatalf("inserts = %v, want keys, then values", tables)
	}
}

// Only "OK <rows>" acknowledges an insert. What may pass is retried, what
// cannot is not, and no error carries the server's text or the endpoint.
func TestSinkFailureClassification(t *testing.T) {
	const private = "private-server-details"
	refuse := func(status int, class string) http.HandlerFunc {
		return func(w http.ResponseWriter, _ *http.Request) {
			if class != "" {
				w.Header().Set("X-TrajectDB-Error-Class", class)
			}
			w.WriteHeader(status)
			_, _ = io.WriteString(w, private)
		}
	}
	for _, tc := range []struct {
		name      string
		answer    http.HandlerFunc
		wantRetry bool
		wantText  string
	}{
		{"bad row", refuse(http.StatusBadRequest, ""), false, "HTTP 400"},
		{"no permission", refuse(http.StatusForbidden, "permission_denied"), false, "permission_denied"},
		{"table missing", refuse(http.StatusBadRequest, "not_found"), false, "no table fi_observed_attribute_keys"},
		{"fixed limit as a 5xx", refuse(http.StatusInternalServerError, "limit_reached"), false, "limit_reached"},
		{"busy", refuse(http.StatusTooManyRequests, ""), true, "HTTP 429"},
		{"disk trouble", refuse(http.StatusInternalServerError, "io"), true, `"io"`},
		{"unavailable", refuse(http.StatusServiceUnavailable, ""), true, "HTTP 503"},
		{"redirect", func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Location", "/credentials-must-not-follow")
			w.WriteHeader(http.StatusTemporaryRedirect)
		}, false, "HTTP 307"},
		{"200 with an error", refuse(http.StatusOK, ""), false, "not confirmed"},
		{"200 without a body", func(http.ResponseWriter, *http.Request) {}, false, "not confirmed"},
		{"200 cut off", func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Content-Length", "100")
			_, _ = io.WriteString(w, "OK 1")
		}, true, "interrupted"},
		{"too slow", func(_ http.ResponseWriter, r *http.Request) {
			_, _ = io.Copy(io.Discard, r.Body)
			<-r.Context().Done()
		}, true, "request failed"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			requests := 0
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				requests++
				tc.answer(w, r)
			}))
			defer server.Close()
			err := newTestSink(t, TrajectDBConfig{URL: server.URL, Timeout: 250 * time.Millisecond}).Insert(context.Background(), testBatch(t))
			var transient transientFailure
			if err == nil || errors.As(err, &transient) != tc.wantRetry || !strings.Contains(err.Error(), tc.wantText) {
				t.Fatalf("Insert: %v (retryable=%t), want retryable=%t and %q", err, errors.As(err, &transient), tc.wantRetry, tc.wantText)
			}
			if strings.Contains(err.Error(), private) || strings.Contains(err.Error(), "127.0.0.1") {
				t.Fatalf("error exposes the server's text or endpoint: %v", err)
			}
			if requests != 1 {
				t.Fatalf("%d requests, want values not written after keys failed", requests)
			}
		})
	}
}

// A failure between the two tables replays the whole record, uncommitted.
func TestConsumerReplaysWhenValuesFailAfterKeys(t *testing.T) {
	failValues := true
	inserts := map[string]int{}
	server := tdbtest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		table := tdbtest.Table(r)
		if table == ValueTable && failValues {
			w.WriteHeader(http.StatusForbidden)
			return
		}
		inserts[table]++
	}))
	defer server.Close()
	raw, err := Encode(testBatch(t))
	if err != nil {
		t.Fatal(err)
	}
	source := &sourceStub{records: []*kgo.Record{{Topic: DefaultTopic, Partition: 0, Offset: 4, Value: raw}}}
	consumer := Consumer{source: source, cfg: KafkaConfig{Topic: DefaultTopic, Timeout: time.Second}, sink: newTestSink(t, TrajectDBConfig{URL: server.URL})}
	if err := consumer.processOnce(context.Background()); err == nil || source.commits != 0 || !reflect.DeepEqual(inserts, map[string]int{KeyTable: 1}) {
		t.Fatal("a failed value insert skipped or committed the record", err, source.commits, inserts)
	}
	failValues = false
	if err := consumer.processOnce(context.Background()); err != nil || source.commits != 1 || !reflect.DeepEqual(inserts, map[string]int{KeyTable: 2, ValueTable: 1}) {
		t.Fatal("partial write did not replay completely", err, source.commits, inserts)
	}
}

func TestSinkRejectsInvalidConfiguration(t *testing.T) {
	for name, cfg := range map[string]TrajectDBConfig{
		"no URL":               {},
		"credentials in URL":   {URL: "http://user:password@db:4318"},
		"query in URL":         {URL: "http://db:4318/?database=x"},
		"not HTTP":             {URL: "tcp://db:9000"},
		"timeout past maximum": {URL: "http://db:4318", Timeout: maxRequestTimeout + 1},
	} {
		if _, err := NewTrajectDBSink(cfg); err == nil || strings.Contains(err.Error(), "password@") {
			t.Errorf("%s: err = %v, want a refusal that hides the URL", name, err)
		}
	}
}
