package curatedwriter

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/future-agi/future-agi/fi-collector/internal/tdbtest"
)

// indexSpan is a row as the converter makes it, as far as IndexSpans reads it.
func indexSpan(id, input, output string) map[string]any {
	return map[string]any{
		"project_id": "p", "trace_id": "t", "id": id, "parent_span_id": "root",
		"start_time": "2026-12-05 09:00:00.000001", "input": input, "output": output,
		"attrs_string":     map[string]string{rootMark: "0", tagsMark: `["a"]`},
		"payload_encoding": PayloadInline, "_version": uint64(7),
	}
}

func TestIndexedTextIsWhatTheListsShow(t *testing.T) {
	long := strings.Repeat("x", maxIndexedBytes)
	for _, tc := range []struct {
		name, text, want string
		whole            bool
	}{
		{"plain", "a needle", "a needle", true},
		{"empty", "", "", true},
		{"a JSON string loses its quotes", `"line\nnext é"`, "line\nnext é", true},
		{"an object stays", `{"a": "b"}`, `{"a": "b"}`, true},
		{"quoted, but no JSON", `"a" and "b"`, "", false},
		{"one quote", `"`, "", false},
		{"half of a pair", `"\ud800"`, "", false},
		{"a zero byte", "a\x00b", "", false},
		{"no UTF-8", "a\xff", "", false},
		{"as long as it may be", long, long, true},
		{"too long", long + "x", "", false},
	} {
		if got, whole := indexedText(tc.text); got != tc.want || whole != tc.whole {
			t.Errorf("%s: %q, %v; want %q, %v", tc.name, got, whole, tc.want, tc.whole)
		}
	}
}

func TestIndexSpansOnARealServer(t *testing.T) {
	server := tdbtest.StartWithSchema(t)
	root := indexSpan("root", "ask", "answer")
	root["parent_span_id"], root["attrs_string"].(map[string]string)[rootMark] = "", "1"
	long := indexSpan("long", "a needle", strings.Repeat("x", maxIndexedBytes+1))
	pointer := indexSpan("pointer", "a needle", "")
	pointer["payload_encoding"] = "pointer"
	spans := []map[string]any{root, indexSpan("child", `"a needle"`, "50% off_now"), long, pointer}
	if err := New(newTestWriter(t, server.URL)).IndexSpans(context.Background(), spans); err != nil {
		t.Fatal(err)
	}
	for i, want := range []string{PayloadIndexed, PayloadIndexed, PayloadInline, "pointer"} {
		if got := spans[i]["payload_encoding"]; got != want {
			t.Errorf("%s: payload_encoding %v, want %s", spans[i]["id"], got, want)
		}
	}
	ids := func(where string) string {
		var found []string
		for _, row := range server.Rows(t, "SELECT span_id FROM "+TableSearchIndex+" WHERE "+where+" ORDER BY span_id") {
			found = append(found, row["span_id"].(string))
		}
		return strings.Join(found, " ")
	}
	for where, want := range map[string]string{
		"1 = 1":                              "child long root",
		"input_text LIKE '%needle%'":         "child",
		`output_text LIKE '%50\\% off\\_n%'`: "child",
		"output_text = ''":                   "long",
		"is_root = 1":                        "root",
		"parent_span_id = 'root'":            "child long",
		"start_ns = 1796461200000001000":     "child long root",
		`tags_text = '["a"]'`:                "child long root",
	} {
		if got := ids(where); got != want {
			t.Errorf("%s: %q, want %q", where, got, want)
		}
	}
}

// A span whose texts could not be indexed must not say that they are, and
// nothing of it goes to a dead-letter file.
func TestSpansStayUnmarkedWithoutTheIndex(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		http.Error(w, "Code: 60. DB::Exception: Not found: table 'span_search_index'", http.StatusNotFound)
	}))
	defer srv.Close()
	writer := newTestWriter(t, srv.URL)
	spans := []map[string]any{indexSpan("a", "x", "y")}
	if err := New(writer).IndexSpans(context.Background(), spans); err == nil {
		t.Error("the failed insert was not reported")
	}
	if got := spans[0]["payload_encoding"]; got != PayloadInline {
		t.Errorf("payload_encoding %v, want %s", got, PayloadInline)
	}
	if st := writer.Snapshot(); st.CuratedRowsDeadLettered+st.RowsDeadLettered != 0 {
		t.Errorf("rows were dead-lettered: %+v", st)
	}
}
