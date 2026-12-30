package server

import (
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"io"
	"log/slog"
	"strconv"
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
func piiWrittenRows(t *testing.T, ch *dbBodies, table string) []map[string]any {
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

func piiWrittenByProject(t *testing.T, ch *dbBodies, table string) map[string]map[string]any {
	t.Helper()
	expected := map[string]bool{
		piiOnProject:     true,
		piiSecondProject: true,
		piiNoKeyProject:  true,
		piiOffProject:    true,
	}
	rows := make(map[string]map[string]any)
	for _, row := range piiWrittenRows(t, ch, table) {
		id, _ := row["project_id"].(string)
		if !expected[id] {
			t.Fatalf("unexpected project row %q in %s", id, table)
		}
		if rows[id] != nil {
			t.Fatalf("duplicate project row in %s", table)
		}
		rows[id] = row
	}
	if len(rows) != len(expected) {
		t.Fatalf("wrote %d project rows in %s, want exact set of %d", len(rows), table, len(expected))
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
	ch, writer := newDBBodies(t)
	s, resp := piiAcceptedExport(t, "application/x-protobuf", td, func(s *Server) {
		s.writer, s.curated = writer, curatedwriter.New(writer)
		s.pii.cfg.IDKeys = keys
	})
	if resp.PartialSuccess().RejectedSpans() != 0 {
		t.Fatal("identity export rejected spans")
	}
	s.drainNow(t.Context())
	return piiWrittenRows(t, ch, "spans"), piiWrittenRows(t, ch, "curated_end_users")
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
	// 62200000000000008 is exactly representable and Luhn-valid; above 2^53
	// shortest formatting would print it as ...010. 1700000000000000000 is
	// above 2^53 with 19 digits and fails Luhn. 4111111111111112 is below
	// 2^53 and fails Luhn. 9007199254740992 is 2^53, which 2^53+1 rounds to.
	const card17, imprecise, belowExact = "62200000000000008", "1700000000000000000", "4111111111111112"
	const atExactLimit = "9007199254740992"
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
			number    float64 // the clean numeric value kept in attrs_number, or 0
		}{
			{"account-prefix", "", "acct12345678-415-555-0100", "acct12345678-" + token("PHONE_NUMBER", "415-555-0100"), 0},
			{"account-prefix-short-label", "", "acct12345-home", "acct12345-home", 0},
			{"slash-label", "", "030/1234567-home", token("PHONE_NUMBER", "030/1234567") + "-home", 0},
			{"extension", "", "member-4155550100 ext. 42", "member-" + token("PHONE_NUMBER", "4155550100 ext. 42"), 0},
			{"dotted-label", "", "415.5550100-home", token("PHONE_NUMBER", "415.5550100") + "-home", 0},
			{"parenthesized-label", "", "(415) 5550100-work", token("PHONE_NUMBER", "(415) 5550100") + "-work", 0},
			{"parenthesized-tight-label", "", "(415)5550100-work", token("PHONE_NUMBER", "(415)5550100") + "-work", 0},
			{"hyphen-slug", "", "user-4155550100", "user-" + token("PHONE_NUMBER", "4155550100"), 0},
			{"glued-slug", "", "order_4155550100x", "order_4155550100x", 0},
			{"uuid", "", uuid, uuid, 0},
			{"uuid-and-phone", "", uuid + " (415) 555-0100", uuid + " " + token("PHONE_NUMBER", "(415) 555-0100"), 0},
			{"declared-string", "phone", "14155550100", token("PHONE_NUMBER", "14155550100"), 0},
			{"declared-int", "phone", int64(14155550100), token("PHONE_NUMBER", "14155550100"), 0},
			{"card-string", "", card, token("CREDIT_CARD", card), 0},
			{"card-int", "", int64(4111111111111111), token("CREDIT_CARD", card), 0},
			{"card-double", "", float64(4111111111111111), token("CREDIT_CARD", card), 0},
			{"card17-string", "", card17, token("CREDIT_CARD", card17), 0},
			{"card17-int", "", int64(62200000000000008), token("CREDIT_CARD", card17), 0},
			{"card17-double", "", float64(62200000000000008), token("CREDIT_CARD", card17), 0},
			{"imprecise-double", "", float64(1700000000000000000), token("CREDIT_CARD", imprecise), 0},
			{"exact-limit-double", "", float64(1 << 53), token("CREDIT_CARD", atExactLimit), 0},
			{"below-exact-double", "", float64(4111111111111112), belowExact, 4111111111111112},
			{"clean-string", "", "12345678", "12345678", 0},
			{"clean-int", "", int64(12345678), "12345678", 12345678},
			{"clean-double", "", float64(12345678), "12345678", 12345678},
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
				if tc.number != 0 {
					if nums["user.id"] != tc.number || strs["user.id"] != nil {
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
	for table, batch := range map[string][]map[string]any{"spans": spans, "curated_end_users": users} {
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
	// Both representations assign collision suffixes in lexical order of the
	// original names, whatever order either one arrives in.
	entries := [][2]string{{"a@example.org", "first"}, {"b@example.org", "writer@example.org"}}
	for _, nestedOrder := range [][]int{{0, 1}, {1, 0}} {
		span, user := piiWriteIdentity(t, nil, func(a pcommon.Map) {
			a.PutStr("user.id", "member")
			m := a.PutEmptyMap("user.metadata")
			for _, i := range nestedOrder {
				m.PutStr(entries[i][0], entries[i][1])
			}
			m.PutStr("<EMAIL_ADDRESS>", "literal")
			// Send the flattened names in the other order and reserve the literal last.
			for j := len(nestedOrder) - 1; j >= 0; j-- {
				e := entries[nestedOrder[j]]
				a.PutStr("user.metadata."+e[0], e[1])
			}
			a.PutStr("user.metadata.<EMAIL_ADDRESS>", "literal")
		})
		attrs := span["attrs_string"].(map[string]any)
		var nested map[string]string
		if err := json.Unmarshal([]byte(user["metadata"].(string)), &nested); err != nil {
			t.Fatal(err)
		}
		for k, v := range map[string]string{"<EMAIL_ADDRESS>": "literal", "<EMAIL_ADDRESS>_2": "first", "<EMAIL_ADDRESS>_3": "<EMAIL_ADDRESS>"} {
			if nested[k] != v || attrs["user.metadata."+k] != v {
				t.Errorf("nested order %v: a redacted name maps to different values in the two rows", nestedOrder)
			}
		}
		if strings.Contains(piiRowJSON(t, span)+piiRowJSON(t, user), "@example.org") {
			t.Error("stored metadata still contains a raw key or value")
		}
	}
}

// A flattened name can carry an address followed by more name segments.
// Metadata is content, so its names keep plain tokens under a signer too.
// The top-level keys of the nested user.metadata, sent as a map or as the
// JSON object of a string, follow the same name rule.
func TestPIIFlattenedMetadataEmailNameRows(t *testing.T) {
	keyed := piiTestIDKeys{piiOnProject: piiscrub.NewIDTokenSigner(sha256.Sum256([]byte("synthetic key")))}
	entries := [][2]string{{"alice@example.com.is_primary", "yes"}, {"bob@example.co.uk.is_primary", "no"}, {"app.version", "2"}}
	// Both names become the same base; the lexically first original keeps it.
	want := map[string]string{"<EMAIL_ADDRESS>.is_primary": "yes", "<EMAIL_ADDRESS>.is_primary_2": "no", "app.version": "2"}
	for _, keys := range []piiTestIDKeys{nil, keyed} {
		for _, nested := range []string{"map", "string"} {
			span, user := piiWriteIdentity(t, keys, func(a pcommon.Map) {
				a.PutStr("user.id", "member")
				for _, e := range entries {
					a.PutStr("user.metadata."+e[0], e[1])
				}
				if nested == "map" {
					m := a.PutEmptyMap("user.metadata")
					for _, e := range entries {
						m.PutStr(e[0], e[1])
					}
				} else {
					a.PutStr("user.metadata", `{"alice@example.com.is_primary": "yes", "bob@example.co.uk.is_primary": "no", "app.version": "2"}`)
				}
			})
			attrs := span["attrs_string"].(map[string]any)
			var meta map[string]string
			if err := json.Unmarshal([]byte(user["metadata"].(string)), &meta); err != nil {
				t.Fatal(err)
			}
			if len(meta) != len(want) {
				t.Fatalf("keyed=%t, nested %s: metadata has %d names, want %d", keys != nil, nested, len(meta), len(want))
			}
			for name, value := range want {
				if attrs["user.metadata."+name] != value {
					t.Fatalf("keyed=%t, nested %s: flattened names did not keep their trailing segments", keys != nil, nested)
				}
				if meta[name] != value {
					t.Fatalf("keyed=%t, nested %s: nested names disagree with the flattened names", keys != nil, nested)
				}
			}
			if strings.Contains(piiRowJSON(t, span)+piiRowJSON(t, user), "@example.co") {
				t.Fatalf("keyed=%t, nested %s: a metadata name kept its address", keys != nil, nested)
			}
		}
	}
}

// Two structured IDs over the native map limit that differ in one email key
// must not merge into one stored identity: neither span keeps one.
func TestPIIOversizedStructuredIDDropsIdentity(t *testing.T) {
	for _, keys := range []piiscrub.IDTokenKeySource{nil, piiscrub.NewIDTokenKeySource("synthetic key")} {
		td, _ := piiIdentityTrace()
		ss := td.ResourceSpans().At(0).ScopeSpans().At(0).Spans()
		ss.At(0).CopyTo(ss.AppendEmpty())
		ss.At(1).SetSpanID([8]byte{0xbb, 2})
		for i, email := range []string{"first@example.org", "second@example.org"} {
			raw := make(map[string]any, 4097)
			for k := 0; k < 4096; k++ {
				raw["k"+strconv.Itoa(k)] = "v"
			}
			raw[email] = "member"
			if err := ss.At(i).Attributes().PutEmptyMap("user.id").FromRaw(raw); err != nil {
				t.Fatal(err)
			}
		}
		ch, writer := newDBBodies(t)
		s, resp := piiAcceptedExport(t, "application/x-protobuf", td, func(s *Server) {
			s.writer, s.curated = writer, curatedwriter.New(writer)
			s.pii.cfg.IDKeys = keys
		})
		if resp.PartialSuccess().RejectedSpans() != 0 {
			t.Fatal("an oversized ID must not reject its span")
		}
		s.drainNow(t.Context())
		spans, users := piiWrittenRows(t, ch, "spans"), piiWrittenRows(t, ch, "curated_end_users")
		if len(spans) != 2 || len(users) != 0 {
			t.Fatalf("wrote %d spans and %d end users, want 2 and 0", len(spans), len(users))
		}
		for _, row := range spans {
			extra, _ := row["attributes_extra"].(map[string]any)
			strs, _ := row["attrs_string"].(map[string]any)
			if row["end_user_id"] != nil || extra["user.id"] != nil || strs["user.id"] != nil {
				t.Fatal("a span kept an identity from a refused structured ID")
			}
			if strings.Contains(piiRowJSON(t, row), "@example.org") {
				t.Fatal("a span kept a raw ID key")
			}
		}
		if got := s.PIIScrubProjectStats(piiOnProject).DroppedIdentities; got != 2 {
			t.Fatalf("dropped identities = %d, want 2", got)
		}
	}
}

// Under a project key, two structured IDs refused at the scrubber's depth
// limit keep no identity rather than sharing one refusal marker. Without a
// key, the backend's plain ID token is kept. The receiver refuses values
// nested past 64 levels, so the walk hook nests each decoded user.id past
// the scrubber's limit of 200 containers before scrubbing it.
func TestPIIDeepStructuredIDDropsKeyedIdentity(t *testing.T) {
	const scrubDepthLimit = 200
	for _, keys := range []piiscrub.IDTokenKeySource{nil, piiscrub.NewIDTokenKeySource("synthetic key")} {
		td, _ := piiIdentityTrace()
		ss := td.ResourceSpans().At(0).ScopeSpans().At(0).Spans()
		ss.At(0).CopyTo(ss.AppendEmpty())
		ss.At(1).SetSpanID([8]byte{0xbb, 2})
		for i, email := range []string{"first@example.org", "second@example.org"} {
			ss.At(i).Attributes().PutStr("user.id", email)
		}
		ch, writer := newDBBodies(t)
		s, resp := piiAcceptedExport(t, "application/x-protobuf", td, func(s *Server) {
			s.writer, s.curated = writer, curatedwriter.New(writer)
			s.pii.cfg.IDKeys = keys
			s.pii.walk = func(rs ptrace.ResourceSpans, c *piiscrub.Cache) (piiscrub.ResourceStats, error) {
				spans := rs.ScopeSpans().At(0).Spans()
				for i := 0; i < spans.Len(); i++ {
					a := spans.At(i).Attributes()
					id, _ := a.Get("user.id")
					text := id.Str()
					child := a.PutEmptySlice("user.id").AppendEmpty()
					for range scrubDepthLimit {
						child = child.SetEmptySlice().AppendEmpty()
					}
					child.SetStr(text)
				}
				return piiscrub.ScrubResourceSpansWithStats(rs, c)
			}
		})
		if resp.PartialSuccess().RejectedSpans() != 0 {
			t.Fatal("a refused structured ID must not reject its span")
		}
		s.drainNow(t.Context())
		spans, users := piiWrittenRows(t, ch, "spans"), piiWrittenRows(t, ch, "curated_end_users")
		if len(spans) != 2 {
			t.Fatalf("wrote %d spans, want 2", len(spans))
		}
		dropped := s.PIIScrubProjectStats(piiOnProject).DroppedIdentities
		for _, row := range spans {
			if strings.Contains(piiRowJSON(t, row), "@example.org") {
				t.Fatal("a span kept a raw ID")
			}
			extra, _ := row["attributes_extra"].(map[string]any)
			strs, _ := row["attrs_string"].(map[string]any)
			if keys == nil {
				plain := detid.EndUserID(piiOnProject, calOrg, "<UNSCANNABLE>", "").String()
				if strs["user.id"] != "<UNSCANNABLE>" || row["end_user_id"] != plain {
					t.Fatal("without a key the span must keep the backend's plain ID token")
				}
				continue
			}
			if row["end_user_id"] != nil || extra["user.id"] != nil || strs["user.id"] != nil {
				t.Fatal("a span kept an identity from a refused structured ID")
			}
		}
		if keys == nil {
			if dropped != 0 {
				t.Fatalf("dropped identities = %d without a key, want 0", dropped)
			}
			continue
		}
		if len(users) != 0 || dropped != 2 {
			t.Fatalf("wrote %d end users and dropped %d identities, want 0 and 2", len(users), dropped)
		}
	}
}

// Under a project key, a structured ID with one leaf refused as invalid UTF-8
// keeps no identity: two users whose IDs differ only in that leaf would
// otherwise share one stored text and end-user row. Without a key, both spans
// keep the content marker inside the ID and share the plain identity.
func TestPIIStructuredIDLeafRefusalDropsKeyedIdentity(t *testing.T) {
	marked := pcommon.NewValueSlice()
	marked.Slice().AppendEmpty().SetStr("member")
	marked.Slice().AppendEmpty().SetStr(piiscrub.UnscannableValue)
	text := marked.AsString()
	plain := detid.EndUserID(piiOnProject, calOrg, text, "").String()
	for _, keys := range []piiscrub.IDTokenKeySource{nil, piiscrub.NewIDTokenKeySource("synthetic key")} {
		td, _ := piiIdentityTrace()
		ss := td.ResourceSpans().At(0).ScopeSpans().At(0).Spans()
		ss.At(0).CopyTo(ss.AppendEmpty())
		ss.At(1).SetSpanID([8]byte{0xbb, 2})
		for i, leaf := range []byte{0xff, 0xfe} {
			id := ss.At(i).Attributes().PutEmptySlice("user.id")
			id.AppendEmpty().SetStr("member")
			id.AppendEmpty().SetEmptyBytes().FromRaw([]byte{leaf})
		}
		ch, writer := newDBBodies(t)
		s, resp := piiAcceptedExport(t, "application/x-protobuf", td, func(s *Server) {
			s.writer, s.curated = writer, curatedwriter.New(writer)
			s.pii.cfg.IDKeys = keys
		})
		if resp.PartialSuccess().RejectedSpans() != 0 {
			t.Fatal("a refused ID leaf must not reject its span")
		}
		s.drainNow(t.Context())
		spans, users := piiWrittenRows(t, ch, "spans"), piiWrittenRows(t, ch, "curated_end_users")
		if len(spans) != 2 {
			t.Fatalf("wrote %d spans, want 2", len(spans))
		}
		dropped := s.PIIScrubProjectStats(piiOnProject).DroppedIdentities
		for _, row := range spans {
			extra, _ := row["attributes_extra"].(map[string]any)
			strs, _ := row["attrs_string"].(map[string]any)
			if keys == nil {
				encoded, err := json.Marshal(extra["user.id"])
				if err != nil || string(encoded) != text || row["end_user_id"] != plain {
					t.Fatal("without a key the span must keep the marker inside its ID")
				}
				continue
			}
			if row["end_user_id"] != nil || extra["user.id"] != nil || strs["user.id"] != nil {
				t.Fatal("a span kept an identity with an unsigned leaf marker")
			}
		}
		if keys == nil {
			if len(users) != 1 || users[0]["user_id"] != text || dropped != 0 {
				t.Fatalf("without a key: wrote %d end users and dropped %d identities, want 1 and 0", len(users), dropped)
			}
			continue
		}
		if len(users) != 0 || dropped != 2 {
			t.Fatalf("wrote %d end users and dropped %d identities, want 0 and 2", len(users), dropped)
		}
	}
}

// Build the server from the startup option alone; no key source is
// installed afterwards. A configured secret must reach both writers.
func TestPIIStartupOptionKeysWriters(t *testing.T) {
	const email, secret = "reader@example.org", "synthetic startup secret"
	for _, configured := range []string{secret, ""} {
		opt, err := StartupPIIScrubOption(slog.New(slog.NewTextHandler(io.Discard, nil)), true, func(key string) string {
			if key == "ID_TOKEN_SECRET" {
				return configured
			}
			return ""
		})
		if err != nil {
			t.Fatal(err)
		}
		ch, writer := newDBBodies(t)
		// The startup option is the server's only scrub option.
		s := New(Config{}, nil, piiTestAuth(t, &piiTestResolver{}), NoopUsageEmitter{}, NoopMetering{}, opt)
		s.writer, s.curated = writer, curatedwriter.New(writer)
		td, attrs := piiIdentityTrace()
		attrs.PutStr("user.id", email)
		const ct = "application/x-protobuf"
		if resp := piiDecodeResponse(t, ct, piiPost(s, ct, piiBody(t, ct, td))); resp.PartialSuccess().RejectedSpans() != 0 {
			t.Fatal("startup-configured export rejected spans")
		}
		s.drainNow(t.Context())
		want := "<EMAIL_ADDRESS>"
		if configured != "" {
			// The project key is derived here from the shared formula, not from
			// NewIDTokenKeySource, so a change to the derivation fails this test:
			// SHA256("tracer.span-row.id-token.v1:" + project id + secret), the
			// same key the backend's salted HMAC uses.
			key := sha256.Sum256([]byte("tracer.span-row.id-token.v1:" + piiOnProject + secret))
			want = "<EMAIL_ADDRESS:" + piiscrub.NewIDTokenSigner(key)(email) + ">"
		}
		spans, users := piiWrittenRows(t, ch, "spans"), piiWrittenRows(t, ch, "curated_end_users")
		if len(spans) != 1 || len(users) != 1 {
			t.Fatalf("wrote %d spans and %d end users, want one each", len(spans), len(users))
		}
		strs, _ := spans[0]["attrs_string"].(map[string]any)
		if strs["user.id"] != want || users[0]["user_id"] != want {
			t.Fatalf("secret configured=%t: the writers did not use the startup key source", configured != "")
		}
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
				ch, writer := newDBBodies(t)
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
				users := piiWrittenByProject(t, ch, "curated_end_users")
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

func TestPIISameDigitsUnderTwoUserIDTypes(t *testing.T) {
	const digits = "14155550100"
	orders := [][2]string{
		{"phone", "custom"},
		{"custom", "phone"},
	}
	for _, mode := range []string{"plain", "keyed"} {
		keys := piiTestIDKeys{}
		if mode == "keyed" {
			keys[piiOnProject] = piiscrub.NewIDTokenSigner(sha256.Sum256([]byte("synthetic dual-type key")))
		}
		wantPhone := "<PHONE_NUMBER>"
		if sign := keys[piiOnProject]; sign != nil {
			wantPhone = "<PHONE_NUMBER:" + sign(digits) + ">"
		}
		for _, order := range orders {
			name := mode + "/" + order[0] + "-then-" + order[1]
			t.Run(name, func(t *testing.T) {
				td := piiTraces("pii-on")
				rs := td.ResourceSpans().At(0)
				rs.Resource().Attributes().PutStr("project_type", "observe")
				ss := rs.ScopeSpans().At(0)
				first := ss.Spans().At(0)
				first.SetName("span-0")
				first.Attributes().PutStr("user.id", digits)
				first.Attributes().PutStr("user.id.type", order[0])
				second := ss.Spans().AppendEmpty()
				second.SetTraceID(first.TraceID())
				second.SetSpanID([8]byte{0x02, 0x02, 0x02, 0x02, 0x02, 0x02, 0x02, 0x02})
				second.SetName("span-1")
				second.Attributes().PutStr("user.id", digits)
				second.Attributes().PutStr("user.id.type", order[1])

				spans, users := piiWriteIdentities(t, td, keys)
				if len(spans) != 2 || len(users) != 2 {
					t.Fatalf("wrote %d spans and %d end users, want 2 each", len(spans), len(users))
				}
				byName := map[string]map[string]any{}
				for _, s := range spans {
					byName[s["name"].(string)] = s
				}
				userByID := map[string]map[string]any{}
				for _, u := range users {
					userByID[u["end_user_id"].(string)] = u
				}
				spanNames := [2]string{"span-0", "span-1"}
				for idx, typ := range order {
					spanRow := byName[spanNames[idx]]
					if spanRow == nil {
						t.Fatalf("missing span-%d", idx)
					}
					wantVal := digits
					if typ == "phone" {
						wantVal = wantPhone
					}
					attrs, _ := spanRow["attrs_string"].(map[string]any)
					if attrs["user.id"] != wantVal {
						t.Fatalf("span-%d (type=%s) user.id = %v, want %q", idx, typ, attrs["user.id"], wantVal)
					}
					wantUUID := detid.EndUserID(piiOnProject, calOrg, wantVal, typ).String()
					if spanRow["end_user_id"] != wantUUID {
						t.Fatalf("span-%d (type=%s) end_user_id = %v, want %q", idx, typ, spanRow["end_user_id"], wantUUID)
					}
					uRow := userByID[wantUUID]
					if uRow == nil || uRow["user_id"] != wantVal {
						t.Fatalf("missing or mismatched end_user row for type=%s: %v", typ, uRow)
					}
				}
			})
		}
	}
}

func TestPIIEndUserIdentityGRPC(t *testing.T) {
	td := piiTraces("pii-off")
	rs := td.ResourceSpans().At(0)
	rs.Resource().Attributes().PutStr("project_type", "observe")
	rs.ScopeSpans().At(0).Spans().At(0).Attributes().PutStr("user.id", "grpc-user")
	ch, writer := newDBBodies(t)
	s, resp := piiAcceptedExport(t, "grpc", td, func(s *Server) {
		s.writer, s.curated = writer, curatedwriter.New(writer)
	})
	if resp.PartialSuccess().RejectedSpans() != 0 {
		t.Fatalf("rejected spans = %d", resp.PartialSuccess().RejectedSpans())
	}
	s.drainNow(t.Context())
	spans, users := piiWrittenRows(t, ch, "spans"), piiWrittenRows(t, ch, "curated_end_users")
	if len(spans) != 1 || len(users) != 1 {
		t.Fatalf("wrote %d spans and %d end users, want one each", len(spans), len(users))
	}
	want := detid.EndUserID(piiOffProject, calOrg, "grpc-user", "").String()
	if spans[0]["end_user_id"] != want || users[0]["end_user_id"] != want || users[0]["user_id"] != "grpc-user" {
		t.Fatalf("gRPC identity rows = %#v / %#v, want %s and grpc-user", spans[0]["end_user_id"], users[0]["end_user_id"], want)
	}
}
