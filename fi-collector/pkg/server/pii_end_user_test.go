package server

import (
	"context"
	"io"
	"log/slog"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"github.com/future-agi/future-agi/fi-collector/pkg/detid"
)

// piiIngestResolver is ingestResolver that can also read PII settings, so the
// Authenticator has a reader: every id reads as known, with redaction
// enabled or not. ingestResolver alone has no reader, so its settings are
// unreadable.
type piiIngestResolver struct {
	ingestResolver
	enabled bool
}

func (r *piiIngestResolver) ReadProjectPIIRedaction(_ context.Context, ids []string) (map[string]auth.PIIRead, error) {
	out := make(map[string]auth.PIIRead, len(ids))
	for _, id := range ids {
		out[id] = auth.PIIRead{Enabled: r.enabled, Known: true}
	}
	return out, nil
}

func (r *piiIngestResolver) ReadProjectPIIRedactionIfIdle(ctx context.Context, ids []string) (map[string]auth.PIIRead, error) {
	return r.ReadProjectPIIRedaction(ctx, ids)
}

// Through the real authenticated HTTP path: a project whose redaction is on,
// or whose setting cannot be read, gets no end_user_id and no end_users row,
// never one derived from the raw user id. A project read fresh as off keeps
// today's id and row from its first request.
func TestEndUserIDFollowsProjectPIIRedaction(t *testing.T) {
	const user = "user-pii@example.test"
	want := detid.EndUserID(calProject, calOrg, user, "").String()
	for _, tc := range []struct {
		name     string
		resolver auth.Resolver
		wantUser bool
	}{
		{"redaction on", &piiIngestResolver{enabled: true}, false},
		{"setting unreadable", &ingestResolver{}, false},
		{"redaction off", &piiIngestResolver{enabled: false}, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg := auth.Config{CacheTTL: time.Minute, WarmTTL: time.Minute}
			a, err := auth.NewWithResolver(cfg, tc.resolver, nil, slog.New(slog.NewTextHandler(io.Discard, nil)))
			if err != nil || a == nil {
				t.Fatalf("real authenticator: %v", err)
			}
			t.Cleanup(a.Close)

			// Each export goes to a new Server sharing a, so each has its
			// own pending rows.
			export := func() (map[string]any, []string) {
				t.Helper()
				s := New(Config{}, nil, a, &recordingUsage{}, NoopMetering{})
				td := makeObserveTraces(calProject, calOrg, user, "sess-pii", 0x01)
				td.ResourceSpans().At(0).Resource().Attributes().PutStr("project_name", "pii-project")
				if rec := authPost(s, protoBody(t, td)); rec.Code != 200 {
					t.Fatalf("export: %d %s", rec.Code, rec.Body.String())
				}
				s.pendMu.Lock()
				defer s.pendMu.Unlock()
				if len(s.pend) != 1 || s.pend[0]["project_id"] != calProject {
					t.Fatalf("rows = %d, want one row of the stamped project", len(s.pend))
				}
				var endUsers []string
				if s.pendCurated != nil {
					for _, eu := range s.pendCurated.EndUsers() {
						endUsers = append(endUsers, eu.EndUserID+"|"+eu.UserID)
					}
				}
				return s.pend[0], endUsers
			}
			check := func(when string, row map[string]any, endUsers []string, wantUser bool) {
				t.Helper()
				if wantUser {
					if row["end_user_id"] != want {
						t.Errorf("%s: end_user_id = %#v, want %s", when, row["end_user_id"], want)
					}
					if len(endUsers) != 1 || endUsers[0] != want+"|"+user {
						t.Errorf("%s: end_users rows = %v, want one %s for %s", when, endUsers, want, user)
					}
				} else {
					if row["end_user_id"] != nil {
						t.Errorf("%s: end_user_id = %#v, want nil (SQL NULL)", when, row["end_user_id"])
					}
					if len(endUsers) != 0 {
						t.Errorf("%s: end_users rows = %v, want none", when, endUsers)
					}
				}
				// The session half is not a user id: it is stamped either way.
				if row["trace_session_id"] == nil {
					t.Errorf("%s: trace_session_id = nil, want the session's id", when)
				}
			}

			row, endUsers := export()
			check("first request", row, endUsers, tc.wantUser)
		})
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
	s := New(Config{}, nil, nil, nil, nil)
	opts := s.convertOptions(preparedExport{piiOff: map[string]struct{}{calProject: {}}})
	if opts.PIIRedacting == nil {
		t.Fatal("PIIRedacting unset on the server path")
	}
	if opts.PIIRedacting(calProject) {
		t.Errorf("project known off converted as redacting")
	}
	if !opts.PIIRedacting("33333333-3333-4333-8333-333333333333") {
		t.Errorf("project not known off converted as not redacting")
	}
	if off := s.piiOffProjects(context.Background(), makeObserveTraces(calProject, calOrg, "u", "s", 0x01)); len(off) != 0 {
		t.Errorf("off set without an authentication result = %v, want empty", off)
	}
	if none := s.convertOptions(preparedExport{}); !none.PIIRedacting(calProject) {
		t.Errorf("project of a request with no readings converted as not redacting")
	}
}
