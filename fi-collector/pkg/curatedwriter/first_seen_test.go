package curatedwriter

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/internal/tdbtest"
	"github.com/future-agi/future-agi/fi-collector/pkg/tdbwriter"
)

func day(n int) time.Time { return time.Date(2026, 12, n, 9, 0, 0, 0, time.UTC) }

// The start of the user's earliest span is kept, whatever is uploaded later.
func TestFirstSeenIsTheEarliestSpanOnARealServer(t *testing.T) {
	server := tdbtest.StartWithSchema(t)
	w := newTestWriter(t, server.URL)
	cw := New(w)
	upload := func(at int, eu EndUser) {
		t.Helper()
		b := NewBatch()
		eu.ProjectID, eu.EndUserID, eu.UserID, eu.FirstSeen = "p", "user-1", "ann", day(at)
		if eu.Metadata == "" {
			eu.Metadata = "{}"
		}
		b.AddEndUser(eu)
		b.AddSession(Session{ProjectID: "p", TraceSessionID: "session-1", ExternalSessionID: "chat", FirstSeen: day(at)})
		if err := cw.Write(context.Background(), b, time.Now().UTC()); err != nil {
			t.Fatal(err)
		}
	}
	for _, step := range []struct {
		name         string
		at           int
		user         EndUser
		want         int
		hash, traits string
	}{
		{name: "new", at: 5, want: 5, traits: "{}"},
		{name: "later upload", at: 10, want: 5, traits: "{}"},
		{name: "late span", at: 3, want: 3, traits: "{}"},
		{name: "later, with a hash", at: 12, user: EndUser{UserIDHash: "H", Metadata: `{"plan":"pro"}`}, want: 3, hash: "H", traits: `{"plan":"pro"}`},
		{name: "later, without", at: 13, want: 3, hash: "H", traits: `{"plan":"pro"}`},
		{name: "late span, without", at: 2, want: 2, hash: "H", traits: `{"plan":"pro"}`},
	} {
		upload(step.at, step.user)
		var got struct{ User, Hash, Traits, Session string }
		body, err := w.Query(context.Background(), "SELECT toString(u.first_seen) AS User, u.user_id_hash AS Hash, u.metadata AS Traits, "+
			"toString(s.first_seen) AS Session FROM curated_end_users AS u INNER JOIN curated_trace_sessions AS s ON s.project_id = u.project_id FORMAT JSONEachRow", nil, 1<<16)
		if err != nil {
			t.Fatal(err)
		}
		if err := json.Unmarshal(body, &got); err != nil {
			t.Fatalf("%s: want one row, got %q", step.name, body)
		}
		want := day(step.want).Format(timeLayout)
		if got.User != want || got.Session != want || got.Hash != step.hash || got.Traits != step.traits {
			t.Errorf("%s: got %+v, want %s, %q, %q", step.name, got, want, step.hash, step.traits)
		}
	}
}

func TestBatchKeepsTheEarliestFirstSeen(t *testing.T) {
	b := NewBatch()
	for _, at := range []int{7, 4, 9} {
		b.AddEndUser(EndUser{EndUserID: "u", FirstSeen: day(at)})
		b.AddSession(Session{TraceSessionID: "s", FirstSeen: day(at)})
	}
	b.AddEndUser(EndUser{EndUserID: "u"}) // a span without a start says nothing
	other := NewBatch()
	other.AddEndUser(EndUser{EndUserID: "u", FirstSeen: day(2)})
	b.Merge(other)
	if got := b.EndUsers()[0].FirstSeen; !got.Equal(day(2)) {
		t.Errorf("user first seen %v, want %v", got, day(2))
	}
	if got := b.Sessions()[0].FirstSeen; !got.Equal(day(4)) {
		t.Errorf("session first seen %v, want %v", got, day(4))
	}
}

// Without an answer the rows are still written, with what the batch knows; a
// deleted user is not brought back, and no first_seen lies ahead.
func TestFirstSeenWithoutAStoredRow(t *testing.T) {
	now := day(20)
	for _, tc := range []struct {
		name  string
		user  EndUser
		known storedRow
		want  time.Time
		hash  string
	}{
		{"not stored", EndUser{FirstSeen: day(5)}, storedRow{}, day(5), ""},
		{"no span start", EndUser{}, storedRow{}, now, ""},
		{"no span start, stored", EndUser{}, storedRow{firstSeen: day(3)}, day(3), ""},
		{"clock ahead", EndUser{FirstSeen: day(25)}, storedRow{}, now, ""},
		{"deleted", EndUser{FirstSeen: day(5)}, storedRow{firstSeen: day(9), userHash: "H", deleted: true}, day(5), ""},
		{"stored later", EndUser{FirstSeen: day(5)}, storedRow{firstSeen: day(9), userHash: "H"}, day(5), "H"},
	} {
		row := endUserRow(tc.user.startedAt(tc.known, now), now)
		if row["first_seen"] != tc.want.Format(timeLayout) || row["user_id_hash"] != tc.hash {
			t.Errorf("%s: first_seen %v, hash %q; want %v, %q", tc.name, row["first_seen"], row["user_id_hash"], tc.want, tc.hash)
		}
	}
}

func TestAFailedFirstSeenReadDoesNotClobberTheRow(t *testing.T) {
	var inserted []string
	srv := httptest.NewServer(tdbtest.Ack(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		if tdbtest.IsInsert(r) {
			inserted = append(inserted, string(body))
			return
		}
		http.Error(w, "no", http.StatusServiceUnavailable)
	})))
	defer srv.Close()
	b := NewBatch()
	b.AddEndUser(EndUser{ProjectID: "p", EndUserID: "u", UserID: "ann", Metadata: "{}", FirstSeen: day(5)})
	err := New(newTestWriter(t, srv.URL)).Write(context.Background(), b, day(9))
	if err == nil || !strings.Contains(err.Error(), "first_seen of "+tableEndUsers) || errors.Is(err, tdbwriter.ErrDeadLetterWrite) {
		t.Errorf("error %v, want the failed read reported cleanly for retry", err)
	}
	if len(inserted) != 0 {
		t.Errorf("inserted %d rows on failed first_seen lookup; want 0 to avoid clobbering historical first_seen", len(inserted))
	}
}
