package clickhouse25exporter

import (
	"context"
	"testing"

	"github.com/future-agi/future-agi/fi-collector/pkg/detid"
)

// The end_user half in a project that redacts PII. The collector can only
// derive end_user_id from the raw user id, while the Python ingest keys it on
// a token it cannot compute, so a redacting project gets neither the span
// column nor the curated end_users row. The session half is not a user id and
// stays.

const piiTestUser = "sarthak@futureagi.com"

// convertPII converts one observe span carrying piiTestUser and session
// "sess-123" in stampProject under opts.
func convertPII(t *testing.T, opts ConvertOptions) (map[string]any, []string) {
	t.Helper()
	traces := buildObserveSpanWith(piiTestUser, true, "", false, "sess-123", true)
	res, err := ConvertWithOptions(context.Background(), traces, nil, opts)
	if err != nil {
		t.Fatal(err)
	}
	if len(res.Rows) != 1 {
		t.Fatalf("rows = %d, want 1", len(res.Rows))
	}
	var endUsers []string
	for _, eu := range res.Identities.EndUsers() {
		endUsers = append(endUsers, eu.EndUserID+"|"+eu.UserID)
	}
	return res.Rows[0], endUsers
}

func TestPIIRedactingProjectStampsNoEndUser(t *testing.T) {
	var asked []string
	row, endUsers := convertPII(t, ConvertOptions{PIIRedacting: func(projectID string) bool {
		asked = append(asked, projectID)
		return true
	}})
	if len(asked) == 0 || asked[0] != stampProject {
		t.Errorf("PIIRedacting asked for %v, want the resource's fi.project_id %s", asked, stampProject)
	}
	if row["end_user_id"] != nil {
		t.Errorf("end_user_id in a redacting project = %#v, want nil (SQL NULL)", row["end_user_id"])
	}
	if len(endUsers) != 0 {
		t.Errorf("end_users rows in a redacting project = %v, want none", endUsers)
	}
	wantSess := detid.TraceSessionID(stampProject, "sess-123").String()
	if row["trace_session_id"] != wantSess {
		t.Errorf("trace_session_id: got %#v want %s", row["trace_session_id"], wantSess)
	}
}

// The setting is applied per resource: in one request carrying a project
// known off and a redacting one, only the off project's span gets the id and
// only it gets an end_users row.
func TestPIIRedactingIsPerResource(t *testing.T) {
	const redactingProject = "33333333-3333-4333-8333-333333333333"
	traces := buildObserveSpanWith(piiTestUser, true, "", false, "sess-123", true)
	rss := traces.ResourceSpans()
	second := rss.AppendEmpty()
	rss.At(0).CopyTo(second)
	second.Resource().Attributes().PutStr("fi.project_id", redactingProject)
	span := second.ScopeSpans().At(0).Spans().At(0)
	span.SetTraceID([16]byte{16, 15, 14, 13, 12, 11, 10, 9, 8, 7, 6, 5, 4, 3, 2, 1})
	span.SetSpanID([8]byte{2, 3, 4, 5, 6, 7, 8, 9})

	res, err := ConvertWithOptions(context.Background(), traces, nil, ConvertOptions{PIIRedacting: func(projectID string) bool {
		return projectID != stampProject
	}})
	if err != nil {
		t.Fatal(err)
	}
	rows := make(map[any]map[string]any, len(res.Rows))
	for _, row := range res.Rows {
		rows[row["project_id"]] = row
	}
	if len(res.Rows) != 2 || len(rows) != 2 {
		t.Fatalf("rows = %d over %d projects, want one per project", len(res.Rows), len(rows))
	}
	wantEU := detid.EndUserID(stampProject, stampOrg, piiTestUser, "").String()
	if off := rows[stampProject]; off == nil || off["end_user_id"] != wantEU {
		t.Errorf("off project's end_user_id = %#v, want %s", off["end_user_id"], wantEU)
	}
	if redacting := rows[redactingProject]; redacting == nil || redacting["end_user_id"] != nil {
		t.Errorf("redacting project's row = %#v, want end_user_id nil (SQL NULL)", redacting)
	}
	var endUsers []string
	for _, eu := range res.Identities.EndUsers() {
		endUsers = append(endUsers, eu.ProjectID+"|"+eu.EndUserID+"|"+eu.UserID)
	}
	if want := stampProject + "|" + wantEU + "|" + piiTestUser; len(endUsers) != 1 || endUsers[0] != want {
		t.Errorf("end_users rows = %v, want only %s", endUsers, want)
	}
}

// A project the setter reports off keeps the raw-derived id and its row,
// exactly as the zero value does.
func TestPIIOffProjectAndZeroOptionsKeepEndUser(t *testing.T) {
	wantEU := detid.EndUserID(stampProject, stampOrg, piiTestUser, "").String()
	for name, opts := range map[string]ConvertOptions{
		"zero value": {},
		"known off":  {PIIRedacting: func(string) bool { return false }},
	} {
		t.Run(name, func(t *testing.T) {
			row, endUsers := convertPII(t, opts)
			if row["end_user_id"] != wantEU {
				t.Errorf("end_user_id: got %#v want %s", row["end_user_id"], wantEU)
			}
			if len(endUsers) != 1 || endUsers[0] != wantEU+"|"+piiTestUser {
				t.Errorf("end_users rows = %v, want one %s for %s", endUsers, wantEU, piiTestUser)
			}
		})
	}
}
