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
	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

type piiTestIDKeys map[string]piiscrub.IDTokenSigner

func (keys piiTestIDKeys) SignerForProject(id string) piiscrub.IDTokenSigner { return keys[id] }

// Read the JSONEachRow bodies sent by the actual batch writers, not the
// pre-conversion pdata.
func piiWrittenRows(t *testing.T, ch *chBodies, table string) []map[string]any {
	t.Helper()
	ch.mu.Lock()
	defer ch.mu.Unlock()
	var rows []map[string]any
	for _, body := range ch.tables[table] {
		for _, line := range bytes.Split(bytes.TrimSpace(body), []byte("\n")) {
			var row map[string]any
			if err := json.Unmarshal(line, &row); err != nil {
				t.Fatalf("invalid %s row: %v", table, err)
			}
			rows = append(rows, row)
		}
	}
	return rows
}

func piiWrittenByProject(t *testing.T, ch *chBodies, table string) map[string]map[string]any {
	t.Helper()
	rows := make(map[string]map[string]any)
	for _, row := range piiWrittenRows(t, ch, table) {
		id, _ := row["project_id"].(string)
		if rows[id] != nil {
			t.Fatalf("duplicate project row in %s", table)
		}
		rows[id] = row
	}
	for _, project := range []string{piiOnProject, piiSecondProject, piiNoKeyProject, piiOffProject} {
		if rows[project] == nil {
			t.Fatalf("missing mixed-project row in %s", table)
		}
	}
	return rows
}

func piiIdentityTrace() (ptrace.Traces, pcommon.Map) {
	td := piiTraces("pii-on")
	rs := td.ResourceSpans().At(0)
	rs.Resource().Attributes().PutStr("project_type", "observe")
	return td, rs.ScopeSpans().At(0).Spans().At(0).Attributes()
}

func piiWriteIdentities(t *testing.T, td ptrace.Traces, keys piiscrub.IDTokenKeySource) ([]map[string]any, []map[string]any) {
	t.Helper()
	ch, writer := newCHBodies(t)
	s, resp := piiAcceptedExport(t, "application/x-protobuf", td, func(s *Server) {
		s.writer, s.curated = writer, curatedwriter.New(writer)
		s.pii.cfg.IDKeys = keys
	})
	if resp.PartialSuccess().RejectedSpans() != 0 {
		t.Fatal("identity export rejected spans")
	}
	s.drainNow(t.Context())
	return piiWrittenRows(t, ch, "spans"), piiWrittenRows(t, ch, "end_users")
}

func piiWriteIdentity(t *testing.T, keys piiTestIDKeys, set func(pcommon.Map)) (map[string]any, map[string]any) {
	t.Helper()
	td, attrs := piiIdentityTrace()
	set(attrs)
	spans, users := piiWriteIdentities(t, td, keys)
	if len(spans) != 1 || len(users) != 1 {
		t.Fatalf("wrote %d spans and %d end users, want one each", len(spans), len(users))
	}
	return spans[0], users[0]
}

func TestPIIScalarIdentityRows(t *testing.T) {
	const card = "4111111111111111"
	const uuid = "(12345678-1234-4abc-8def-123456789012)"
	for _, mode := range []string{"plain", "keyed"} {
		keys := piiTestIDKeys{}
		if mode == "keyed" {
			keys[piiOnProject] = piiscrub.NewIDTokenSigner(sha256.Sum256([]byte("synthetic key")))
		}
		token := func(entity, text string) string {
			if sign := keys[piiOnProject]; sign != nil {
				return "<" + entity + ":" + sign(text) + ">"
			}
			return "<" + entity + ">"
		}
		for _, tc := range []struct {
			name, typ string
			sent      any
			want      string
			numeric   bool
		}{
			{"account-prefix", "", "acct12345678-415-555-0100", "acct12345678-" + token("PHONE_NUMBER", "415-555-0100"), false},
			{"extension", "", "member-4155550100 ext. 42", "member-" + token("PHONE_NUMBER", "4155550100 ext. 42"), false},
			{"uuid", "", uuid, uuid, false},
			{"uuid-and-phone", "", uuid + " (415) 555-0100", uuid + " " + token("PHONE_NUMBER", "(415) 555-0100"), false},
			{"declared-string", "phone", "14155550100", token("PHONE_NUMBER", "14155550100"), false},
			{"declared-int", "phone", int64(14155550100), token("PHONE_NUMBER", "14155550100"), false},
			{"card-string", "", card, token("CREDIT_CARD", card), false},
			{"card-int", "", int64(4111111111111111), token("CREDIT_CARD", card), false},
			{"card-double", "", float64(4111111111111111), token("CREDIT_CARD", card), false},
			{"clean-string", "", "12345678", "12345678", false},
			{"clean-int", "", int64(12345678), "12345678", true},
			{"clean-double", "", float64(12345678), "12345678", true},
		} {
			t.Run(mode+"/"+tc.name, func(t *testing.T) {
				span, user := piiWriteIdentity(t, keys, func(a pcommon.Map) {
					if err := a.PutEmpty("user.id").FromRaw(tc.sent); err != nil {
						t.Fatal(err)
					}
					if tc.typ != "" {
						a.PutStr("user.id.type", tc.typ)
					}
				})
				id := detid.EndUserID(piiOnProject, calOrg, tc.want, tc.typ).String()
				if span["end_user_id"] != id || user["end_user_id"] != id || user["user_id"] != tc.want {
					t.Fatal("stored identity did not use the expected ID text")
				}
				strs, _ := span["attrs_string"].(map[string]any)
				nums, _ := span["attrs_number"].(map[string]any)
				if tc.numeric {
					if nums["user.id"] != float64(12345678) || strs["user.id"] != nil {
						t.Fatal("clean numeric ID did not retain its numeric column")
					}
				} else if strs["user.id"] != tc.want || nums["user.id"] != nil {
					t.Fatal("span ID was not stored exclusively as the expected text")
				}
			})
		}
	}
}

func TestPIISignedIDRoundTripThroughWriters(t *testing.T) {
	keys := piiTestIDKeys{piiOnProject: func(string) string { return "123456789012" }}
	write := func(sent string) string {
		span, user := piiWriteIdentity(t, keys, func(a pcommon.Map) { a.PutStr("user.id", sent) })
		attrs := span["attrs_string"].(map[string]any)
		id := attrs["user.id"].(string)
		if user["user_id"] != id || span["end_user_id"] != user["end_user_id"] {
			t.Fatal("span and end-user rows disagree")
		}
		return id
	}
	first := write("reader@example.org")
	if first != "<EMAIL_ADDRESS:123456789012>" || write(first) != first {
		t.Fatal("signed ID changed on second export")
	}
	if write(first+" 415-555-0100") != first+" <PHONE_NUMBER:123456789012>" {
		t.Fatal("the digest must not shield adjacent ID text")
	}
}

func TestPIIStructuredIdentityRows(t *testing.T) {
	source := piiscrub.NewIDTokenKeySource("synthetic key")
	sign := source.SignerForProject(piiOnProject)
	td, _ := piiIdentityTrace()
	ss := td.ResourceSpans().At(0).ScopeSpans().At(0).Spans()
	ss.At(0).CopyTo(ss.AppendEmpty())
	ss.At(1).SetSpanID([8]byte{0xbb, 2})
	want := make(map[string]string)
	for i, email := range []string{"first@example.org", "second@example.org"} {
		ss.At(i).Attributes().PutEmptySlice("user.id").AppendEmpty().SetStr(email)
		id := pcommon.NewValueSlice()
		id.Slice().AppendEmpty().SetStr("<EMAIL_ADDRESS:" + sign(email) + ">")
		want[detid.EndUserID(piiOnProject, calOrg, id.AsString(), "").String()] = id.AsString()
	}
	spans, users := piiWriteIdentities(t, td, source)
	for table, batch := range map[string][]map[string]any{"spans": spans, "end_users": users} {
		seen := map[string]bool{}
		for _, row := range batch {
			id, _ := row["end_user_id"].(string)
			text, ok := want[id]
			if !ok || seen[id] {
				t.Fatalf("%s did not retain distinct signed identities", table)
			}
			if table == "spans" {
				extra, _ := row["attributes_extra"].(map[string]any)
				encoded, err := json.Marshal(extra["user.id"])
				if err != nil || string(encoded) != text {
					t.Fatal("span did not store the signed array")
				}
			} else if row["user_id"] != text {
				t.Fatal("curated row did not store the signed array text")
			}
			seen[id] = true
		}
		if len(seen) != 2 {
			t.Fatalf("expected two distinct IDs in %s", table)
		}
	}
}

func TestPIIMetadataKeyRows(t *testing.T) {
	span, user := piiWriteIdentity(t, nil, func(a pcommon.Map) {
		a.PutStr("user.id", "member")
		m := a.PutEmptyMap("user.metadata")
		m.PutStr("a@example.org", "first")
		m.PutStr("b@example.org", "writer@example.org")
		m.PutStr("<EMAIL_ADDRESS>", "literal")
		// Reverse the two colliding names and reserve the literal last.
		a.PutStr("user.metadata.b@example.org", "writer@example.org")
		a.PutStr("user.metadata.a@example.org", "first")
		a.PutStr("user.metadata.<EMAIL_ADDRESS>", "literal")
	})
	attrs := span["attrs_string"].(map[string]any)
	var nested map[string]string
	if err := json.Unmarshal([]byte(user["metadata"].(string)), &nested); err != nil {
		t.Fatal(err)
	}
	for k, v := range map[string]string{"<EMAIL_ADDRESS>": "literal", "<EMAIL_ADDRESS>_2": "first", "<EMAIL_ADDRESS>_3": "<EMAIL_ADDRESS>"} {
		if nested[k] != v || attrs["user.metadata."+k] != v {
			t.Error("metadata representation lost a key or value")
		}
	}
	if strings.Contains(piiRowJSON(t, span)+piiRowJSON(t, user), "@example.org") {
		t.Error("stored metadata still contains a raw key or value")
	}
}

func TestPIIEndUserAttributesThroughBatchWriters(t *testing.T) {
	const email, phone = "reader@example.org", "+1 415 555 0100"
	const metadata = `{"contact": "` + email + `"}`
	keys := piiTestIDKeys{}
	for _, project := range []string{piiOnProject, piiSecondProject} {
		keys[project] = piiscrub.NewIDTokenSigner(sha256.Sum256([]byte("tracer.span-row.id-token.v1:" + project + "synthetic-secret")))
	}
	for _, mode := range []string{"no-key", "keyed"} {
		for _, transport := range []string{"application/json", "application/x-protobuf", "grpc"} {
			t.Run(mode+"/"+transport, func(t *testing.T) {
				td := piiTraces("pii-on", "pii-off", "pii-second", "pii-no-key")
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
						s.pii.cfg.IDKeys = keys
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
					if project != piiOffProject {
						id, hash = "<EMAIL_ADDRESS>", "<PHONE_NUMBER>"
						if sign := keys[project]; mode == "keyed" && sign != nil {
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
