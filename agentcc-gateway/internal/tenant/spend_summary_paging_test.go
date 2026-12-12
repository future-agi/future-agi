package tenant

// OME-1159: the all-org spend summary of a large install is read in pages, so
// it does not hit the 10 MiB body bound or the 30 s timeout of one response.
// A control plane that pages answers result.next_cursor; one that does not
// answers the whole summary, which is then still bounded and refused, named,
// when over the bound.

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

// bigOrg writes one org's summary entry with n per-key entries of about 1 KiB.
func bigOrg(b *strings.Builder, org string, n int) {
	fmt.Fprintf(b, `%q:{"total_spend":1.5,"per_model":{"gpt-4o":1.5},"per_key":{`, org)
	pad := strings.Repeat("k", 1000)
	for i := 0; i < n; i++ {
		if i > 0 {
			b.WriteByte(',')
		}
		fmt.Fprintf(b, `%q:0.01`, fmt.Sprintf("%s-%s-%d", org, pad, i))
	}
	b.WriteString(`}}`)
}

func TestSpendSummaryOverTheSizeBoundIsReadInPages(t *testing.T) {
	const pages = 3
	var mu sync.Mutex
	var queries []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		queries = append(queries, r.URL.RawQuery)
		mu.Unlock()
		if r.URL.Query().Get("page_size") == "" {
			t.Errorf("summary asked without page_size: %s", r.URL.RawQuery)
		}
		page := 0
		if c := r.URL.Query().Get("cursor"); c != "" {
			page, _ = strconv.Atoi(strings.TrimPrefix(c, "c"))
		}
		var b strings.Builder
		b.WriteString(`{"status":true,"result":{"period":"monthly","period_start":"2026-11-01T00:00:00Z","orgs":{`)
		bigOrg(&b, fmt.Sprintf("org-%d", page), 4*1024) // about 4 MiB a page, over 10 MiB in all
		b.WriteString(`}`)
		if page+1 < pages {
			fmt.Fprintf(&b, `,"next_cursor":"c%d"`, page+1)
		} else {
			b.WriteString(`,"next_cursor":""`)
		}
		b.WriteString(`}}`)
		w.Write([]byte(b.String()))
	}))
	defer srv.Close()

	summary, err := SyncSpendFromControlPlane(context.Background(), srv.URL, "synthetic-admin-token", "monthly")
	if err != nil {
		t.Fatalf("a paged summary over 10 MiB in all: %v", err)
	}
	if len(summary.Orgs) != pages {
		t.Fatalf("%d orgs merged from %d pages, want %d", len(summary.Orgs), pages, pages)
	}
	for i := 0; i < pages; i++ {
		org := summary.Orgs[fmt.Sprintf("org-%d", i)]
		if org.TotalSpend != 1.5 || len(org.PerKey) != 4*1024 || org.PerModel["gpt-4o"] != 1.5 {
			t.Errorf("org-%d merged as total %v, %d keys", i, org.TotalSpend, len(org.PerKey))
		}
	}
	if summary.Period != "monthly" || summary.PeriodStart != "2026-11-01T00:00:00Z" {
		t.Errorf("period %q start %q", summary.Period, summary.PeriodStart)
	}
	if len(queries) != pages || !strings.Contains(queries[1], "cursor=c1") || !strings.Contains(queries[2], "cursor=c2") {
		t.Errorf("queries %v, want %d pages following next_cursor", queries, pages)
	}
}

func TestSpendSummaryOverTheSizeBoundWithoutPagingIsRefusedNamed(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var b strings.Builder
		b.WriteString(`{"status":true,"result":{"period":"monthly","orgs":{`)
		bigOrg(&b, "org-big", 11*1024)
		b.WriteString(`}}}`)
		w.Write([]byte(b.String()))
	}))
	defer srv.Close()
	_, err := SyncSpendFromControlPlane(context.Background(), srv.URL, "", "monthly")
	if !errors.Is(err, ErrSpendSummaryTooLarge) {
		t.Fatalf("an 11 MiB unpaged summary: %v, want ErrSpendSummaryTooLarge", err)
	}
}

// A control plane that does not page answers as before: one response, read
// whole, never asked for a second page.
func TestSpendSummaryWithoutPagingIsOneRequest(t *testing.T) {
	var asked int
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		asked++
		w.Write([]byte(`{"status":true,"result":{"period":"monthly","orgs":{"org-a":{"total_spend":2}}}}`))
	}))
	defer srv.Close()
	summary, err := SyncSpendFromControlPlane(context.Background(), srv.URL, "", "monthly")
	if err != nil || asked != 1 || summary.Orgs["org-a"].TotalSpend != 2 {
		t.Fatalf("unpaged summary: %+v %v after %d requests", summary, err, asked)
	}
}

// Each page has its own timeout; a page slower than it fails the read as a
// timeout.
func TestSpendSummaryPageSlowerThanItsTimeoutFailsAsTimeout(t *testing.T) {
	prev := SpendSummaryPageTimeout
	SpendSummaryPageTimeout = 200 * time.Millisecond
	defer func() { SpendSummaryPageTimeout = prev }()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		select {
		case <-r.Context().Done():
		case <-time.After(3 * time.Second):
		}
	}))
	defer srv.Close()
	_, err := SyncSpendFromControlPlane(context.Background(), srv.URL, "", "monthly")
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("a page slower than its timeout: %v, want context.DeadlineExceeded", err)
	}
}

// A paging answer that breaks the contract is refused, never half-seeded: an
// org on two pages, a cursor that repeats, or a page of another period.
func TestSpendSummaryPagingContractBreachesAreRefused(t *testing.T) {
	for _, tc := range []struct {
		name  string
		pages []string
	}{
		{"org on two pages", []string{
			`{"status":true,"result":{"period":"monthly","period_start":"2026-11-01T00:00:00Z","orgs":{"org-a":{"total_spend":1}},"next_cursor":"c1"}}`,
			`{"status":true,"result":{"period":"monthly","period_start":"2026-11-01T00:00:00Z","orgs":{"org-a":{"total_spend":2}},"next_cursor":""}}`,
		}},
		{"cursor repeats", []string{
			`{"status":true,"result":{"period":"monthly","period_start":"2026-11-01T00:00:00Z","orgs":{"org-a":{"total_spend":1}},"next_cursor":"c1"}}`,
			`{"status":true,"result":{"period":"monthly","period_start":"2026-11-01T00:00:00Z","orgs":{"org-b":{"total_spend":2}},"next_cursor":"c1"}}`,
		}},
		{"page of another period start", []string{
			`{"status":true,"result":{"period":"monthly","period_start":"2026-11-01T00:00:00Z","orgs":{"org-a":{"total_spend":1}},"next_cursor":"c1"}}`,
			`{"status":true,"result":{"period":"monthly","period_start":"2026-12-01T00:00:00Z","orgs":{"org-b":{"total_spend":2}},"next_cursor":""}}`,
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			n := 0
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if n >= len(tc.pages) {
					w.Write([]byte(tc.pages[len(tc.pages)-1]))
					return
				}
				w.Write([]byte(tc.pages[n]))
				n++
			}))
			defer srv.Close()
			summary, err := SyncSpendFromControlPlane(context.Background(), srv.URL, "", "monthly")
			if err == nil || !strings.HasPrefix(err.Error(), "spend sync: parsing response") {
				t.Fatalf("%s: %+v %v, want a refused (bad response) read", tc.name, summary, err)
			}
		})
	}
}
