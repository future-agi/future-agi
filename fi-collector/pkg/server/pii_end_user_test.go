package server

import (
	"context"
	"net/http"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"github.com/future-agi/future-agi/fi-collector/pkg/detid"
)

// In enforce mode only a fresh off reading permits an end_user_id and an
// end_users row on the first authenticated request. With the scrubber off,
// redaction is off for every project: identity is kept without reading any
// setting, even for a project the resolver would report as redacting.
func TestEndUserIDFollowsProjectPIIRedaction(t *testing.T) {
	const user = "user-pii@example.test"
	for _, tc := range []struct {
		name, project, id string
		scrub             PIIScrubConfig
		wantReads         int64
		wantUser          bool
	}{
		{"redaction on", "pii-on", piiOnProject, piiEnforce, 1, false},
		{"redaction off", "pii-off", piiOffProject, piiEnforce, 1, true},
		{"scrub off, project off", "pii-off", piiOffProject, PIIScrubConfig{Mode: PIIScrubOff}, 0, true},
		{"scrub off, project on", "pii-on", piiOnProject, PIIScrubConfig{Mode: PIIScrubOff}, 0, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r := &piiTestResolver{}
			s := piiHTTPServer(t, r, tc.scrub)
			td := makeObserveTraces(tc.id, calOrg, user, "sess-pii", 0x01)
			td.ResourceSpans().At(0).Resource().Attributes().PutStr("project_name", tc.project)
			if rec := authPost(s, protoBody(t, td)); rec.Code != http.StatusOK {
				t.Fatalf("export: %d %s", rec.Code, rec.Body.String())
			}
			if got := r.reads.Load(); got != tc.wantReads {
				t.Errorf("settings reads = %d, want %d", got, tc.wantReads)
			}
			s.pendMu.Lock()
			defer s.pendMu.Unlock()
			if len(s.pend) != 1 || s.pend[0]["project_id"] != tc.id {
				t.Fatal("expected one row of the stamped project")
			}
			if s.pendCurated == nil {
				t.Fatal("missing curated identities")
			}
			row := s.pend[0]
			wantSession := detid.TraceSessionID(tc.id, "sess-pii").String()
			sessions := s.pendCurated.Sessions()
			if row["trace_session_id"] != wantSession || len(sessions) != 1 || sessions[0].TraceSessionID != wantSession {
				t.Error("expected the session identity regardless of redaction")
			}
			endUsers := s.pendCurated.EndUsers()
			if tc.wantUser {
				want := detid.EndUserID(tc.id, calOrg, user, "").String()
				if row["end_user_id"] != want || len(endUsers) != 1 || endUsers[0].EndUserID != want || endUsers[0].UserID != user {
					t.Error("fresh off project did not keep its end_user_id and matching end_users row")
				}
			} else if row["end_user_id"] != nil || len(endUsers) != 0 {
				t.Error("got an end_user_id or end_users row without a fresh off reading")
			}
		})
	}

	t.Run("setting unreadable", func(t *testing.T) {
		// With no reader and no prior reading, enforce refuses the whole request.
		a := realTestAuth(t, &ingestResolver{}, time.Minute)
		s := New(Config{}, nil, a, NoopUsageEmitter{}, NoopMetering{}, WithPIIScrub(piiEnforce))
		td := makeObserveTraces(calProject, calOrg, user, "sess-pii", 0x01)
		td.ResourceSpans().At(0).Resource().Attributes().PutStr("project_name", "pii-project")
		if rec := authPost(s, protoBody(t, td)); rec.Code != http.StatusServiceUnavailable {
			t.Fatalf("export: %d, want 503", rec.Code)
		}
		s.pendMu.Lock()
		defer s.pendMu.Unlock()
		if len(s.pend) != 0 || (s.pendCurated != nil && !s.pendCurated.Empty()) {
			t.Error("unresolved request stored spans or curated identities")
		}
	})
}

func TestEndUserIDUsesScrubSnapshot(t *testing.T) {
	r := &piiTestResolver{}
	s := piiHTTPServer(t, r, piiEnforce)
	raceLimit, grace := s.auth.PIIReadLimits()
	// Reverse the resolver's on/off answers. The other two projects may pass
	// content unchanged, but neither has a fresh off reading for identity.
	var calls int
	s.pii.settings = func(context.Context, string, *auth.ResolveResult, []string) map[string]auth.PIIReading {
		calls++
		return map[string]auth.PIIReading{
			piiOnProject:      {State: auth.PIIFresh},
			piiOffProject:     {State: auth.PIIFresh, Enabled: true},
			piiUnknownProject: {State: auth.PIIStale, Age: raceLimit - time.Nanosecond},
			piiDeletedProject: {State: auth.PIIRefreshFailed, Age: grace},
		}
	}
	td := piiTraces("pii-on", "pii-off", "pii-unknown", "pii-deleted")
	for i, user := range []string{"fresh-off", "fresh-on", "stale", "grace"} {
		rs := td.ResourceSpans().At(i)
		rs.Resource().Attributes().PutStr("project_type", "observe")
		attrs := rs.ScopeSpans().At(0).Spans().At(0).Attributes()
		attrs.PutStr("user.id", user)
		attrs.PutStr("session.id", "sess-pii")
	}
	const ct = "application/x-protobuf"
	resp := piiDecodeResponse(t, ct, piiPost(s, ct, piiBody(t, ct, td)))
	if calls != 1 || r.reads.Load() != 0 {
		t.Errorf("settings hook calls = %d, resolver reads = %d; want 1 and 0", calls, r.reads.Load())
	}
	if n := resp.PartialSuccess().RejectedSpans(); n != 0 {
		t.Fatalf("rejected spans = %d, want 0", n)
	}
	rows := piiRows(s)
	want := detid.EndUserID(piiOnProject, calOrg, "fresh-off", "").String()
	for _, id := range []string{piiOnProject, piiOffProject, piiUnknownProject, piiDeletedProject} {
		if len(rows[id]) != 1 {
			t.Fatalf("project %s: got %d rows, want one", id, len(rows[id]))
		}
		row := rows[id][0]
		if id == piiOffProject {
			piiAssertScrubbedRow(t, row)
		} else {
			piiAssertRawRow(t, row)
		}
		if row["trace_session_id"] != detid.TraceSessionID(id, "sess-pii").String() {
			t.Errorf("project %s: wrong session identity", id)
		}
		if id == piiOnProject {
			if row["end_user_id"] != want {
				t.Error("fresh off project lost its end_user_id")
			}
		} else if row["end_user_id"] != nil {
			t.Errorf("project %s: got an end_user_id without a fresh off reading", id)
		}
	}
	s.pendMu.Lock()
	defer s.pendMu.Unlock()
	if s.pendCurated == nil {
		t.Fatal("missing curated identities")
	}
	users := s.pendCurated.EndUsers()
	if len(users) != 1 || users[0].ProjectID != piiOnProject || users[0].EndUserID != want || users[0].UserID != "fresh-off" {
		t.Error("expected exactly the fresh off project's end_users row")
	}
}

// Only a fresh reading of off lets a project keep its end_user_id; every
// other reading, the zero value included, redacts.
func TestPIIOffOnlyForFreshOff(t *testing.T) {
	for _, tc := range []struct {
		reading auth.PIIReading
		want    bool
	}{
		{auth.PIIReading{State: auth.PIIFresh}, true},
		{auth.PIIReading{State: auth.PIIFresh, Enabled: true}, false},
		{auth.PIIReading{State: auth.PIIStale}, false},
		{auth.PIIReading{State: auth.PIINeverRead}, false},
		{auth.PIIReading{State: auth.PIIRefreshFailed}, false},
		{auth.PIIReading{State: auth.PIIOutOfScope}, false},
		{auth.PIIReading{}, false},
	} {
		if got := piiOff(tc.reading); got != tc.want {
			t.Errorf("piiOff(%+v) = %v, want %v", tc.reading, got, tc.want)
		}
	}
}

// The server never takes the converter's no-redaction default: a project not
// in the request's off set, including every project of a request with no
// authentication result, is converted as redacting.
func TestConvertOptionsRedactUnlessKnownOff(t *testing.T) {
	s := piiHTTPServer(t, &piiTestResolver{}, piiEnforce)
	s.pii.settings = func(context.Context, string, *auth.ResolveResult, []string) map[string]auth.PIIReading {
		return map[string]auth.PIIReading{calProject: {State: auth.PIIFresh}}
	}
	td := makeObserveTraces(calProject, calOrg, "u", "s", 0x01)
	out, err := s.scrubPII(t.Context(), "", &auth.ResolveResult{}, td)
	if err != nil {
		t.Fatal(err)
	}
	opts := s.convertOptions(preparedExport{pii: out})
	if opts.PIIRedacting == nil {
		t.Fatal("PIIRedacting unset on the server path")
	}
	if opts.PIIRedacting(calProject) {
		t.Errorf("project known off converted as redacting")
	}
	if !opts.PIIRedacting("33333333-3333-4333-8333-333333333333") {
		t.Errorf("project not known off converted as not redacting")
	}
	out, err = s.scrubPII(t.Context(), "", nil, td)
	if err != nil {
		t.Fatal(err)
	}
	if none := s.convertOptions(preparedExport{pii: out}); !none.PIIRedacting(calProject) {
		t.Errorf("project of a request with no readings converted as not redacting")
	}
}
