package tenant

// OME-1159: a control plane without paging (for example after a control-plane
// rollback) that rejects unknown query fields answers the paged spend summary
// request 400 {"page_size":["Unknown field."]}. The gateway then asks again
// once without page_size or cursor (the request from before paging), reads
// that answer as the whole summary under the one-response bounds, and stays
// unpaged for that control plane until restart, with one value-free WARN.
// Only a 400 to the first request of a read falls back: any other refusal
// keeps its class, and a 400 to a later page (a cursor sent) is a bad
// response.

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync"
	"testing"
	"time"
)

const unpagedFallbackWarn = "spend summary: control plane does not page (400 to page_size); using the unpaged summary until restart"

// drfUnknownField is how a control plane that rejects unknown query fields
// answers page_size.
const drfUnknownField = `{"page_size":["Unknown field."]}`

// fallbackLog records every log line written while it is the default logger.
type fallbackLog struct {
	mu   sync.Mutex
	recs []slog.Record
}

func (h *fallbackLog) Enabled(context.Context, slog.Level) bool { return true }
func (h *fallbackLog) Handle(_ context.Context, r slog.Record) error {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.recs = append(h.recs, r.Clone())
	return nil
}
func (h *fallbackLog) WithAttrs([]slog.Attr) slog.Handler { return h }
func (h *fallbackLog) WithGroup(string) slog.Handler      { return h }

// lines returns the lines logged with msg, each as its level and attributes.
func (h *fallbackLog) lines(msg string) []string {
	h.mu.Lock()
	defer h.mu.Unlock()
	var out []string
	for _, r := range h.recs {
		if r.Message != msg {
			continue
		}
		line := r.Level.String()
		r.Attrs(func(a slog.Attr) bool {
			line += " " + a.String()
			return true
		})
		out = append(out, line)
	}
	return out
}

func captureFallbackLog(t *testing.T) *fallbackLog {
	t.Helper()
	h := &fallbackLog{}
	prev := slog.Default()
	slog.SetDefault(slog.New(h))
	t.Cleanup(func() { slog.SetDefault(prev) })
	return h
}

// queryLog records the query of every spend summary request a fake control
// plane is asked.
type queryLog struct {
	mu sync.Mutex
	q  []url.Values
}

func (l *queryLog) add(r *http.Request) int {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.q = append(l.q, r.URL.Query())
	return len(l.q)
}

func (l *queryLog) all() []url.Values {
	l.mu.Lock()
	defer l.mu.Unlock()
	return append([]url.Values(nil), l.q...)
}

func paged(q url.Values) bool { return q.Has("page_size") || q.Has("cursor") }

// controlPlaneURL is srv's URL under a path of its own, so the control plane
// a test marks as not paging is never another test's (a later test server can
// reuse a closed one's port).
func controlPlaneURL(srv *httptest.Server, path string) string { return srv.URL + "/" + path }

const unpagedSummary = `{"status":true,"result":{"period":"monthly","period_start":"2026-11-01T00:00:00Z","orgs":{"org-a":{"total_spend":2.5,"per_key":{"key-a":2.5}},"org-b":{"total_spend":1}}}}`

func refusePageSize(w http.ResponseWriter) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusBadRequest)
	w.Write([]byte(drfUnknownField))
}

func TestSpendSummaryControlPlaneThatRefusesPageSizeGetsTheUnpagedSummary(t *testing.T) {
	logs := captureFallbackLog(t)
	var queries queryLog
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		queries.add(r)
		if paged(r.URL.Query()) {
			refusePageSize(w)
			return
		}
		w.Write([]byte(unpagedSummary))
	}))
	defer srv.Close()
	base := controlPlaneURL(srv, "refuses-page-size")

	summary, err := SyncSpendFromControlPlane(context.Background(), base, "synthetic-admin-token", "monthly")
	if err != nil {
		t.Fatalf("a control plane that refuses page_size: %v, want the unpaged summary", err)
	}
	if len(summary.Orgs) != 2 || summary.Orgs["org-a"].TotalSpend != 2.5 || summary.Orgs["org-a"].PerKey["key-a"] != 2.5 || summary.Orgs["org-b"].TotalSpend != 1 {
		t.Fatalf("unpaged summary read as %+v", summary)
	}
	q := queries.all()
	if len(q) != 2 {
		t.Fatalf("%d requests %v, want the paged one and one unpaged retry", len(q), q)
	}
	if !q[0].Has("page_size") || q[0].Has("cursor") {
		t.Errorf("first request %v, want page_size and no cursor", q[0])
	}
	if paged(q[1]) || q[1].Get("period") != "monthly" {
		t.Errorf("retry %v, want the unpaged request: period only", q[1])
	}
	warns := logs.lines(unpagedFallbackWarn)
	if len(warns) != 1 || warns[0] != "WARN" {
		t.Fatalf("fallback lines %q, want one value-free WARN %q", warns, unpagedFallbackWarn)
	}

	// The same process asks that control plane unpaged from now on: one
	// request, no page_size, no second WARN.
	summary, err = SyncSpendFromControlPlane(context.Background(), base, "synthetic-admin-token", "monthly")
	if err != nil || len(summary.Orgs) != 2 {
		t.Fatalf("second read: %+v %v", summary, err)
	}
	if q = queries.all(); len(q) != 3 || paged(q[2]) {
		t.Fatalf("second read asked %v, want one more request, unpaged", q[2:])
	}
	if warns := logs.lines(unpagedFallbackWarn); len(warns) != 1 {
		t.Fatalf("fallback WARN logged %d times, want once", len(warns))
	}
}

// The unpaged retry keeps the one-response bounds: an answer over 10 MiB is
// ErrSpendSummaryTooLarge, and an answer that carries a next cursor is refused
// (a summary read in part is never seeded). A retry that fails is that
// failure, and the next read pages again.
func TestSpendSummaryUnpagedRetryKeepsItsBoundsAndAFailedRetryIsNotRemembered(t *testing.T) {
	for _, tc := range []struct {
		name    string
		unpaged func(w http.ResponseWriter)
		check   func(error) bool
	}{
		{"over the size bound", func(w http.ResponseWriter) {
			var b strings.Builder
			b.WriteString(`{"status":true,"result":{"period":"monthly","orgs":{`)
			bigOrg(&b, "org-big", 11*1024)
			b.WriteString(`}}}`)
			w.Write([]byte(b.String()))
		}, func(err error) bool { return errors.Is(err, ErrSpendSummaryTooLarge) }},
		{"answers a next cursor", func(w http.ResponseWriter) {
			w.Write([]byte(`{"status":true,"result":{"period":"monthly","orgs":{"org-a":{"total_spend":1}},"next_cursor":"c1"}}`))
		}, func(err error) bool {
			return err != nil && strings.HasPrefix(err.Error(), "spend sync: parsing response")
		}},
		{"control plane unavailable", func(w http.ResponseWriter) {
			w.WriteHeader(http.StatusServiceUnavailable)
		}, func(err error) bool {
			var s *SpendSyncStatusError
			return errors.As(err, &s) && s.StatusCode == http.StatusServiceUnavailable
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			logs := captureFallbackLog(t)
			var queries queryLog
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				queries.add(r)
				if paged(r.URL.Query()) {
					refusePageSize(w)
					return
				}
				tc.unpaged(w)
			}))
			defer srv.Close()
			base := controlPlaneURL(srv, "unpaged-retry-fails")
			summary, err := SyncSpendFromControlPlane(context.Background(), base, "", "monthly")
			if summary != nil || !tc.check(err) {
				t.Fatalf("unpaged retry %s: %+v %v", tc.name, summary, err)
			}
			q := queries.all()
			if len(q) != 2 || !q[0].Has("page_size") || paged(q[1]) {
				t.Fatalf("requests %v, want paged then one unpaged retry", q)
			}
			if warns := logs.lines(unpagedFallbackWarn); len(warns) != 0 {
				t.Errorf("fallback WARN %q for a retry that failed", warns)
			}
			_, _ = SyncSpendFromControlPlane(context.Background(), base, "", "monthly")
			if q = queries.all(); len(q) != 4 || !q[2].Has("page_size") {
				t.Fatalf("next read asked %v, want paged again", q[2:])
			}
		})
	}
}

// GUARD: only a 400 falls back. A first request refused 401/403 (the admin
// token), 5xx or timed out keeps its failure, is not asked again unpaged, and
// the next read still pages.
func TestSpendSummaryFirstRequestRefusedOtherThan400IsNotRetriedUnpaged(t *testing.T) {
	for _, code := range []int{http.StatusUnauthorized, http.StatusForbidden, http.StatusInternalServerError, http.StatusBadGateway, http.StatusServiceUnavailable, http.StatusGatewayTimeout} {
		t.Run(fmt.Sprint(code), func(t *testing.T) {
			var queries queryLog
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				queries.add(r)
				w.WriteHeader(code)
				w.Write([]byte(drfUnknownField))
			}))
			defer srv.Close()
			base := controlPlaneURL(srv, fmt.Sprintf("refuses-%d", code))
			_, err := SyncSpendFromControlPlane(context.Background(), base, "synthetic-admin-token", "monthly")
			var s *SpendSyncStatusError
			if !errors.As(err, &s) || s.StatusCode != code {
				t.Fatalf("first request refused %d: %v, want that status", code, err)
			}
			_, _ = SyncSpendFromControlPlane(context.Background(), base, "synthetic-admin-token", "monthly")
			q := queries.all()
			if len(q) != 2 || !q[0].Has("page_size") || !q[1].Has("page_size") {
				t.Fatalf("requests %v, want one paged request a read, never unpaged", q)
			}
		})
	}
	t.Run("timeout", func(t *testing.T) {
		prev := SpendSummaryPageTimeout
		SpendSummaryPageTimeout = 200 * time.Millisecond
		defer func() { SpendSummaryPageTimeout = prev }()
		var queries queryLog
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			queries.add(r)
			select {
			case <-r.Context().Done():
			case <-time.After(3 * time.Second):
			}
		}))
		defer srv.Close()
		_, err := SyncSpendFromControlPlane(context.Background(), controlPlaneURL(srv, "times-out"), "", "monthly")
		if !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("first request timed out: %v, want context.DeadlineExceeded", err)
		}
		if q := queries.all(); len(q) != 1 || !q[0].Has("page_size") {
			t.Fatalf("requests %v, want the one paged request", q)
		}
	})
}

// GUARD: a 400 to a later page (a cursor sent) breaks the paging contract: it
// is the read's failure (a bad response), never retried unpaged, and the next
// read still pages.
func TestSpendSummary400ToALaterPageIsNotAFallback(t *testing.T) {
	logs := captureFallbackLog(t)
	var queries queryLog
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		queries.add(r)
		if r.URL.Query().Has("cursor") {
			refusePageSize(w)
			return
		}
		w.Write([]byte(`{"status":true,"result":{"period":"monthly","period_start":"2026-11-01T00:00:00Z","orgs":{"org-a":{"total_spend":1}},"next_cursor":"c1"}}`))
	}))
	defer srv.Close()
	base := controlPlaneURL(srv, "refuses-page-two")
	summary, err := SyncSpendFromControlPlane(context.Background(), base, "", "monthly")
	var s *SpendSyncStatusError
	if summary != nil || !errors.As(err, &s) || s.StatusCode != http.StatusBadRequest {
		t.Fatalf("400 to page 2: %+v %v, want the read failed with status 400", summary, err)
	}
	_, _ = SyncSpendFromControlPlane(context.Background(), base, "", "monthly")
	q := queries.all()
	if len(q) != 4 {
		t.Fatalf("requests %v, want two pages a read, no unpaged retry", q)
	}
	for i, want := range []string{"", "c1", "", "c1"} {
		if !q[i].Has("page_size") || q[i].Get("cursor") != want {
			t.Errorf("request %d %v, want page_size with cursor %q", i, q[i], want)
		}
	}
	if warns := logs.lines(unpagedFallbackWarn); len(warns) != 0 {
		t.Errorf("fallback WARN %q for a 400 to page 2", warns)
	}
}
