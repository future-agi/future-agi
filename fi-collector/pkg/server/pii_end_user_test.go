package server

import (
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"strings"
	"testing"

	"github.com/future-agi/future-agi/fi-collector/pkg/curatedwriter"
	"github.com/future-agi/future-agi/fi-collector/pkg/detid"
	"github.com/future-agi/future-agi/fi-collector/pkg/piiscrub"
)

type piiTestIDKeys map[string]piiscrub.IDTokenSigner

func (keys piiTestIDKeys) SignerForProject(id string) piiscrub.IDTokenSigner { return keys[id] }

// Read the JSONEachRow bodies sent by the actual batch writers, not the
// pre-conversion pdata. Require a row from each project for each table.
func piiWrittenByProject(t *testing.T, ch *chBodies, table string) map[string]map[string]any {
	t.Helper()
	ch.mu.Lock()
	defer ch.mu.Unlock()
	rows := make(map[string]map[string]any)
	for _, body := range ch.tables[table] {
		for _, line := range bytes.Split(bytes.TrimSpace(body), []byte("\n")) {
			var row map[string]any
			if err := json.Unmarshal(line, &row); err != nil {
				t.Fatalf("invalid %s row: %v", table, err)
			}
			id, _ := row["project_id"].(string)
			if rows[id] != nil {
				t.Fatalf("duplicate project row in %s", table)
			}
			rows[id] = row
		}
	}
	if len(rows) != 2 || rows[piiOnProject] == nil || rows[piiOffProject] == nil {
		t.Fatalf("missing mixed-project batch in %s", table)
	}
	return rows
}

func TestPIIEndUserAttributesThroughBatchWriters(t *testing.T) {
	const email, phone = "reader@example.org", "+1 415 555 0100"
	const metadata = `{"contact": "` + email + `"}`
	sign := piiscrub.NewIDTokenSigner(sha256.Sum256([]byte("tracer.span-row.id-token.v1:" + piiOnProject + "synthetic-secret")))
	for _, mode := range []string{"no-key", "keyed"} {
		for _, transport := range []string{"application/json", "application/x-protobuf", "grpc"} {
			t.Run(mode+"/"+transport, func(t *testing.T) {
				td := piiTraces("pii-on", "pii-off")
				for i := 0; i < td.ResourceSpans().Len(); i++ {
					rs := td.ResourceSpans().At(i)
					rs.Resource().Attributes().PutStr("project_type", "observe")
					rs.Resource().Attributes().PutInt("user.id", 123456789)
					rs.Resource().Attributes().PutStr("langfuse.user.id", email)
					a := rs.ScopeSpans().At(0).Spans().At(0).Attributes()
					a.PutStr("user.id", email)
					a.PutStr("user.id.hash", phone)
					a.PutStr("langfuse.user.id", "account "+email)
					a.PutStr("user.metadata", metadata)
					a.PutStr("user.metadata.contact.name", phone)
				}
				ch, writer := newCHBodies(t)
				s, resp := piiAcceptedExport(t, transport, td, func(s *Server) {
					s.writer, s.curated = writer, curatedwriter.New(writer)
					if mode == "keyed" {
						s.pii.cfg.IDKeys = piiTestIDKeys{piiOnProject: sign}
					}
				})
				if resp.PartialSuccess().RejectedSpans() != 0 {
					t.Fatal("mixed-project export rejected spans")
				}
				s.drainNow(t.Context())
				spans := piiWrittenByProject(t, ch, "spans")
				users := piiWrittenByProject(t, ch, "end_users")
				for project, row := range spans {
					id, hash, meta, flat := email, phone, metadata, phone
					user := users[project]
					if project == piiOnProject {
						id, hash = "<EMAIL_ADDRESS>", "<PHONE_NUMBER>"
						if mode == "keyed" {
							id, hash = "<EMAIL_ADDRESS:"+sign(email)+">", "<PHONE_NUMBER:"+sign(phone)+">"
						}
						meta, flat = `{"contact": "<EMAIL_ADDRESS>"}`, "<PHONE_NUMBER>"
						for _, written := range []map[string]any{row, user} {
							text := piiRowJSON(t, written)
							if strings.Contains(text, email) || strings.Contains(text, phone) {
								t.Fatal("redacting project wrote a raw contact")
							}
						}
					}
					attrs, _ := row["attrs_string"].(map[string]any)
					if attrs["user.id"] != id || attrs["user.id.hash"] != hash || attrs["langfuse.user.id"] != "account "+id ||
						attrs["user.metadata"] != meta || attrs["user.metadata.contact.name"] != flat {
						t.Error("stored attributes did not follow the project's ID and content rules")
					}
					res, _ := row["resource_attrs"].(map[string]any)
					if res["user.id"] != float64(123456789) || res["langfuse.user.id"] != id {
						t.Error("resource ID value or type changed incorrectly")
					}
					wantUUID := detid.EndUserID(project, calOrg, id, "").String()
					if row["end_user_id"] != wantUUID || user["end_user_id"] != wantUUID ||
						user["user_id"] != id || user["user_id_hash"] != hash || user["metadata"] != meta {
						t.Error("curated end user and span did not use the same stored identity")
					}
				}
			})
		}
	}
}
