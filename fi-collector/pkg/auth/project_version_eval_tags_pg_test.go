package auth

import (
	"context"
	"encoding/json"
	"reflect"
	"sync"
	"testing"
	"time"

	"github.com/google/uuid"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

const evalTagsSchema = `
CREATE TABLE model_hub_evaltemplate (
	id uuid PRIMARY KEY,
	name varchar(2000) NOT NULL,
	organization_id uuid NULL,
	workspace_id uuid NULL,
	owner varchar(50) NOT NULL,
	deleted boolean NOT NULL
);

CREATE TABLE tracer_custom_eval_config (
	id uuid PRIMARY KEY,
	project_id uuid NOT NULL REFERENCES tracer_project(id),
	eval_template_id uuid NOT NULL REFERENCES model_hub_evaltemplate(id),
	name varchar(255) NULL,
	config jsonb NULL,
	mapping jsonb NULL,
	filters jsonb NULL,
	error_localizer boolean NOT NULL,
	kb_id_id uuid NULL,
	model varchar(255) NULL,
	eval_group_id uuid NULL,
	pinned_version_id uuid NULL,
	created_at timestamptz NOT NULL,
	updated_at timestamptz NOT NULL,
	deleted boolean NOT NULL,
	deleted_at timestamptz NULL
);
CREATE UNIQUE INDEX unique_name_project_idx ON tracer_custom_eval_config (name, project_id) WHERE NOT deleted;
`

func insertEvalTemplate(f routingFixture, name string, org, ws *string, owner string, deleted bool) string {
	f.t.Helper()
	id := uuid.NewString()
	f.exec(`INSERT INTO model_hub_evaltemplate (id, name, organization_id, workspace_id, owner, deleted)
 VALUES ($1, $2, $3, $4, $5, $6)`, id, name, org, ws, owner, deleted)
	return id
}

func readVersionEvalTags(t *testing.T, f routingFixture, versionID string) []map[string]any {
	t.Helper()
	var raw []byte
	if err := f.pool.QueryRow(context.Background(), `SELECT eval_tags FROM tracer_project_version WHERE id=$1`, versionID).Scan(&raw); err != nil {
		t.Fatalf("read eval_tags for %s: %v", versionID, err)
	}
	var out []map[string]any
	if err := json.Unmarshal(raw, &out); err != nil {
		t.Fatalf("unmarshal eval_tags %q: %v", string(raw), err)
	}
	return out
}

func TestPostgresProjectVersionEvalTagsPersistedOnCreate(t *testing.T) {
	v := newVersionAuth(t)
	v.f.exec(evalTagsSchema)
	ctx := context.Background()
	project := v.newProject("experiment")

	org := v.result.OrgID
	ws := v.result.WorkspaceID
	systemTpl := insertEvalTemplate(v.f, "factual_accuracy", nil, nil, "system", false)
	wsTpl := insertEvalTemplate(v.f, "custom_judge", &org, &ws, "user", false)

	rawTags := `[
		{
			"eval_name": "factual_accuracy",
			"custom_eval_name": "fact-check",
			"type": "OBSERVATION_SPAN_TYPE",
			"value": "LLM",
			"mapping": {"input": "input.value", "output": "output.value", "context": null},
			"model": "turing_flash"
		},
		{
			"eval_name": "custom_judge",
			"custom_eval_name": "judge-check",
			"mapping": "{\"input\":\"input.value\"}",
			"value": 1e400
		},
		{
			"eval_name": "factual_accuracy",
			"custom_eval_name": "fact-check",
			"type": "OBSERVATION_SPAN_TYPE",
			"value": "CHAIN",
			"mapping": {"input": "ignored.on.duplicate"}
		}
	]`

	td := ptrace.NewTraces()
	attrs := versionResource(td, project, "", "run-1")
	attrs.PutStr("eval_tags", rawTags)
	if dropped, err := StampResourceAttrs(ctx, v.a, v.key, td, v.result); err != nil || dropped != 0 {
		t.Fatalf("stamp run-1: dropped %d, err %v", dropped, err)
	}
	v1ID := getStrAttr(attrs, "fi.project_version_id")
	if v1ID == "" {
		t.Fatal("run-1 was not stamped with fi.project_version_id")
	}

	if n := v.f.count(`SELECT count(*) FROM tracer_custom_eval_config WHERE project_id=$1 AND NOT deleted`, project); n != 2 {
		t.Fatalf("custom eval config count = %d, want 2", n)
	}

	var factCfgID, factTplID string
	var factMapping, factConfig, factFilters []byte
	var factErrLoc bool
	var factModel *string
	if err := v.f.pool.QueryRow(ctx, `SELECT id::text, eval_template_id::text, mapping, config, filters, error_localizer, model
 FROM tracer_custom_eval_config WHERE project_id=$1 AND name='fact-check' AND NOT deleted`, project).
		Scan(&factCfgID, &factTplID, &factMapping, &factConfig, &factFilters, &factErrLoc, &factModel); err != nil {
		t.Fatalf("read fact-check config: %v", err)
	}
	if factTplID != systemTpl || factErrLoc || factModel == nil || *factModel != "turing_flash" {
		t.Fatalf("fact-check config tpl=%s errLoc=%v model=%v", factTplID, factErrLoc, factModel)
	}
	var gotFactMapping map[string]any
	if err := json.Unmarshal(factMapping, &gotFactMapping); err != nil {
		t.Fatalf("unmarshal fact mapping: %v", err)
	}
	wantFactMapping := map[string]any{"input": "input.value", "output": "output.value", "context": nil}
	if !reflect.DeepEqual(gotFactMapping, wantFactMapping) {
		t.Fatalf("fact mapping = %#v, want %#v", gotFactMapping, wantFactMapping)
	}
	if string(factConfig) != "{}" || string(factFilters) != "{}" {
		t.Fatalf("fact config/filters = (%s, %s), want ({}, {})", string(factConfig), string(factFilters))
	}

	var judgeCfgID, judgeTplID string
	var judgeMapping []byte
	var judgeModel *string
	if err := v.f.pool.QueryRow(ctx, `SELECT id::text, eval_template_id::text, mapping, model
 FROM tracer_custom_eval_config WHERE project_id=$1 AND name='judge-check' AND NOT deleted`, project).
		Scan(&judgeCfgID, &judgeTplID, &judgeMapping, &judgeModel); err != nil {
		t.Fatalf("read judge-check config: %v", err)
	}
	if judgeTplID != wsTpl || judgeModel != nil {
		t.Fatalf("judge-check config tpl=%s model=%v, want tpl=%s model=nil", judgeTplID, judgeModel, wsTpl)
	}
	var gotJudgeMapping map[string]any
	if err := json.Unmarshal(judgeMapping, &gotJudgeMapping); err != nil {
		t.Fatalf("unmarshal judge mapping: %v", err)
	}
	if !reflect.DeepEqual(gotJudgeMapping, map[string]any{"input": "input.value"}) {
		t.Fatalf("judge mapping = %#v, want input=input.value", gotJudgeMapping)
	}

	gotV1Tags := readVersionEvalTags(t, v.f, v1ID)
	wantV1Tags := []map[string]any{
		{"custom_eval_config_id": factCfgID, "type": "OBSERVATION_SPAN_TYPE", "value": "LLM"},
		{"custom_eval_config_id": judgeCfgID, "type": nil, "value": nil},
		{"custom_eval_config_id": factCfgID, "type": "OBSERVATION_SPAN_TYPE", "value": "CHAIN"},
	}
	if !reflect.DeepEqual(gotV1Tags, wantV1Tags) {
		t.Fatalf("run-1 eval_tags = %#v, want %#v", gotV1Tags, wantV1Tags)
	}

	// Re-stamping the existing version with different eval_tags leaves stored eval_tags untouched.
	tdAgain := ptrace.NewTraces()
	attrsAgain := versionResource(tdAgain, project, "", "run-1")
	attrsAgain.PutStr("eval_tags", `[{"eval_name":"custom_judge","custom_eval_name":"should-not-create","type":"OBSERVATION_SPAN_TYPE","value":"TOOL"}]`)
	if _, err := StampResourceAttrs(ctx, v.a, v.key, tdAgain, v.result); err != nil {
		t.Fatalf("re-stamp run-1: %v", err)
	}
	if got := getStrAttr(attrsAgain, "fi.project_version_id"); got != v1ID {
		t.Fatalf("re-stamped %q, want %s", got, v1ID)
	}
	if !reflect.DeepEqual(readVersionEvalTags(t, v.f, v1ID), wantV1Tags) {
		t.Fatal("existing version eval_tags were modified")
	}
	if n := v.f.count(`SELECT count(*) FROM tracer_custom_eval_config WHERE project_id=$1 AND name='should-not-create'`, project); n != 0 {
		t.Fatal("existing version created a new custom eval config")
	}

	// A second version reusing fact-check reuses the existing CustomEvalConfig row without overwriting it.
	tdV2 := ptrace.NewTraces()
	attrsV2 := versionResource(tdV2, project, "", "run-2")
	attrsV2.PutStr("eval_tags", `[{"eval_name":"custom_judge","custom_eval_name":"fact-check","type":"OBSERVATION_SPAN_TYPE","value":"AGENT","mapping":{"input":"different"}}]`)
	if _, err := StampResourceAttrs(ctx, v.a, v.key, tdV2, v.result); err != nil {
		t.Fatalf("stamp run-2: %v", err)
	}
	v2ID := getStrAttr(attrsV2, "fi.project_version_id")
	gotV2Tags := readVersionEvalTags(t, v.f, v2ID)
	wantV2Tags := []map[string]any{
		{"custom_eval_config_id": factCfgID, "type": "OBSERVATION_SPAN_TYPE", "value": "AGENT"},
	}
	if !reflect.DeepEqual(gotV2Tags, wantV2Tags) {
		t.Fatalf("run-2 eval_tags = %#v, want %#v", gotV2Tags, wantV2Tags)
	}

	// Soft-deleting fact-check lets a third version create a fresh active CustomEvalConfig with the same name.
	v.f.exec(`UPDATE tracer_custom_eval_config SET deleted=true WHERE id=$1`, factCfgID)
	tdV3 := ptrace.NewTraces()
	attrsV3 := versionResource(tdV3, project, "", "run-3")
	attrsV3.PutStr("eval_tags", `[{"eval_name":"factual_accuracy","custom_eval_name":"fact-check","type":"OBSERVATION_SPAN_TYPE","value":"LLM"}]`)
	if _, err := StampResourceAttrs(ctx, v.a, v.key, tdV3, v.result); err != nil {
		t.Fatalf("stamp run-3: %v", err)
	}
	v3ID := getStrAttr(attrsV3, "fi.project_version_id")
	gotV3Tags := readVersionEvalTags(t, v.f, v3ID)
	if len(gotV3Tags) != 1 || gotV3Tags[0]["custom_eval_config_id"] == factCfgID || gotV3Tags[0]["custom_eval_config_id"] == "" {
		t.Fatalf("run-3 eval_tags = %#v, want a new config id distinct from soft-deleted %s", gotV3Tags, factCfgID)
	}
	if n := v.f.count(`SELECT count(*) FROM tracer_custom_eval_config WHERE id=$1 AND mapping IS NULL`, gotV3Tags[0]["custom_eval_config_id"]); n != 1 {
		t.Fatalf("run-3 new config did not persist NULL mapping")
	}
}

func TestPostgresProjectVersionEvalTagsTemplateScopeAndAmbiguity(t *testing.T) {
	pool := routingDatabase(t)
	f := routingFixture{t: t, pool: pool}
	f.exec(projectVersionSchema)
	f.exec(evalTagsSchema)
	pg := routingResolver(pool, columnsPresent)
	ctx := context.Background()

	org1, org2 := uuid.NewString(), uuid.NewString()
	wsDefault := newVersionWorkspace(f, pg, org1, true)
	wsA := newVersionWorkspace(f, pg, org1, false)
	wsB := newVersionWorkspace(f, pg, org1, false)
	wsOtherOrg := newVersionWorkspace(f, pg, org2, true)

	projDefault := wsDefault.newProject("experiment")
	projA := wsA.newProject("experiment")
	projB := wsB.newProject("experiment")

	// Templates covering every workspace/org/builtin/deleted/ambiguity rule from Django's test_otel_eval_template_scope.py.
	wsBOnly := "ws-b-only"
	insertEvalTemplate(f, wsBOnly, &org1, &wsB.ws, "user", false)

	defaultOnly := "default-ws-only"
	defaultTplID := insertEvalTemplate(f, defaultOnly, &org1, &wsDefault.ws, "user", false)

	legacyOrgOnly := "legacy-org-only"
	legacyTplID := insertEvalTemplate(f, legacyOrgOnly, &org1, nil, "user", false)

	sharedName := "shared-judge"
	sharedA := insertEvalTemplate(f, sharedName, &org1, &wsA.ws, "user", false)
	sharedB := insertEvalTemplate(f, sharedName, &org1, &wsB.ws, "user", false)

	builtinName := "builtin-sys"
	builtinID := insertEvalTemplate(f, builtinName, nil, nil, "system", false)

	insertEvalTemplate(f, "orgless-user", nil, nil, "user", false)
	insertEvalTemplate(f, "scoped-sys", nil, &wsB.ws, "system", false)
	insertEvalTemplate(f, "other-org-user", &org2, &wsOtherOrg.ws, "user", false)
	insertEvalTemplate(f, "other-org-sys", &org2, &wsOtherOrg.ws, "system", false)
	insertEvalTemplate(f, "deleted-own", &org1, &wsA.ws, "user", true)

	ambiguousName := "ambiguous-tpl"
	insertEvalTemplate(f, ambiguousName, nil, nil, "system", false)
	insertEvalTemplate(f, ambiguousName, &org1, &wsA.ws, "user", false)

	// Non-default wsA: refuses sibling, default-ws, legacy, unscoped, other-org, deleted, and ambiguous templates;
	// resolves only its own shared-judge and builtin-sys.
	wsATags := []EvalTagInput{
		{EvalName: wsBOnly, CustomEvalName: "deny-sibling", Type: "OBSERVATION_SPAN_TYPE", Value: "LLM"},
		{EvalName: defaultOnly, CustomEvalName: "deny-default", Type: "OBSERVATION_SPAN_TYPE", Value: "LLM"},
		{EvalName: legacyOrgOnly, CustomEvalName: "deny-legacy", Type: "OBSERVATION_SPAN_TYPE", Value: "LLM"},
		{EvalName: "orgless-user", CustomEvalName: "deny-orgless", Type: "OBSERVATION_SPAN_TYPE", Value: "LLM"},
		{EvalName: "scoped-sys", CustomEvalName: "deny-scoped-sys", Type: "OBSERVATION_SPAN_TYPE", Value: "LLM"},
		{EvalName: "other-org-user", CustomEvalName: "deny-other-user", Type: "OBSERVATION_SPAN_TYPE", Value: "LLM"},
		{EvalName: "other-org-sys", CustomEvalName: "deny-other-sys", Type: "OBSERVATION_SPAN_TYPE", Value: "LLM"},
		{EvalName: "deleted-own", CustomEvalName: "deny-deleted", Type: "OBSERVATION_SPAN_TYPE", Value: "LLM"},
		{EvalName: ambiguousName, CustomEvalName: "deny-ambiguous", Type: "OBSERVATION_SPAN_TYPE", Value: "LLM"},
		{EvalName: sharedName, CustomEvalName: "ok-shared-a", Type: "OBSERVATION_SPAN_TYPE", Value: "LLM"},
		{EvalName: builtinName, CustomEvalName: "ok-builtin", Type: "OBSERVATION_SPAN_TYPE", Value: "CHAIN"},
	}
	vAID, skippedA, err := pg.GetOrCreateProjectVersionWithEvalTags(ctx, org1, wsA.ws, projA, "", "ws-a-v1", wsATags)
	if err != nil {
		t.Fatalf("wsA create: %v", err)
	}
	if skippedA != 9 {
		t.Fatalf("wsA skipped = %d, want 9", skippedA)
	}
	tagsA := readVersionEvalTags(t, f, vAID)
	if len(tagsA) != 2 {
		t.Fatalf("wsA stored tags = %#v, want 2", tagsA)
	}
	if f.count(`SELECT count(*) FROM tracer_custom_eval_config WHERE project_id=$1`, projA) != 2 {
		t.Fatal("wsA created configs for refused templates")
	}
	if f.count(`SELECT count(*) FROM tracer_custom_eval_config WHERE project_id=$1 AND name='ok-shared-a' AND eval_template_id=$2`, projA, sharedA) != 1 {
		t.Fatal("wsA ok-shared-a did not bind to wsA's template")
	}
	if f.count(`SELECT count(*) FROM tracer_custom_eval_config WHERE project_id=$1 AND name='ok-builtin' AND eval_template_id=$2`, projA, builtinID) != 1 {
		t.Fatal("wsA ok-builtin did not bind to builtin system template")
	}

	// Sibling wsB resolves its own shared-judge template, not wsA's.
	vBID, skippedB, err := pg.GetOrCreateProjectVersionWithEvalTags(ctx, org1, wsB.ws, projB, "", "ws-b-v1", []EvalTagInput{
		{EvalName: sharedName, CustomEvalName: "ok-shared-b", Type: "OBSERVATION_SPAN_TYPE", Value: "LLM"},
	})
	if err != nil || skippedB != 0 || vBID == "" {
		t.Fatalf("wsB create: id=%q skipped=%d err=%v", vBID, skippedB, err)
	}
	if f.count(`SELECT count(*) FROM tracer_custom_eval_config WHERE project_id=$1 AND name='ok-shared-b' AND eval_template_id=$2`, projB, sharedB) != 1 {
		t.Fatal("wsB ok-shared-b did not bind to wsB's template")
	}

	// Default workspace resolves default-ws and legacy workspace_id IS NULL templates, but refuses non-default wsB.
	vDefID, skippedDef, err := pg.GetOrCreateProjectVersionWithEvalTags(ctx, org1, wsDefault.ws, projDefault, "", "def-v1", []EvalTagInput{
		{EvalName: wsBOnly, CustomEvalName: "deny-wsb", Type: "OBSERVATION_SPAN_TYPE", Value: "LLM"},
		{EvalName: defaultOnly, CustomEvalName: "ok-default", Type: "OBSERVATION_SPAN_TYPE", Value: "LLM"},
		{EvalName: legacyOrgOnly, CustomEvalName: "ok-legacy", Type: "OBSERVATION_SPAN_TYPE", Value: "LLM"},
	})
	if err != nil || skippedDef != 1 {
		t.Fatalf("default ws create: id=%q skipped=%d err=%v", vDefID, skippedDef, err)
	}
	if f.count(`SELECT count(*) FROM tracer_custom_eval_config WHERE project_id=$1 AND name='ok-default' AND eval_template_id=$2`, projDefault, defaultTplID) != 1 {
		t.Fatal("default ws did not bind ok-default")
	}
	if f.count(`SELECT count(*) FROM tracer_custom_eval_config WHERE project_id=$1 AND name='ok-legacy' AND eval_template_id=$2`, projDefault, legacyTplID) != 1 {
		t.Fatal("default ws did not bind ok-legacy")
	}

	// Inactive workspace refuses even built-in system templates.
	f.exec(`UPDATE accounts_workspace SET is_active=false WHERE id=$1`, wsA.ws)
	vInactiveID, skippedInactive, err := pg.GetOrCreateProjectVersionWithEvalTags(ctx, org1, wsA.ws, projA, "", "ws-a-inactive", []EvalTagInput{
		{EvalName: builtinName, CustomEvalName: "deny-inactive-builtin", Type: "OBSERVATION_SPAN_TYPE", Value: "LLM"},
	})
	if err != nil || skippedInactive != 1 || vInactiveID == "" {
		t.Fatalf("inactive ws create: id=%q skipped=%d err=%v", vInactiveID, skippedInactive, err)
	}
	if got := readVersionEvalTags(t, f, vInactiveID); len(got) != 0 {
		t.Fatalf("inactive ws persisted eval_tags %#v, want empty", got)
	}
}

func TestPostgresProjectVersionEvalTagsRollbackOnIDRace(t *testing.T) {
	v := newVersionAuth(t)
	v.f.exec(evalTagsSchema)
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()

	winner, loser := v.newProject("experiment"), v.newProject("experiment")
	insertEvalTemplate(v.f, "factual_accuracy", nil, nil, "system", false)
	id := uuid.NewString()

	tx, err := v.f.pool.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback(ctx)
	if _, err := tx.Exec(ctx, `INSERT INTO tracer_project_version (id, project_id, name, version, created_at, updated_at, deleted)
 VALUES ($1, $2, 'winner', 'v1', now(), now(), false)`, id, winner); err != nil {
		t.Fatal(err)
	}

	var got string
	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		td := ptrace.NewTraces()
		attrs := versionResource(td, loser, id, "loser")
		attrs.PutStr("eval_tags", `[{"eval_name":"factual_accuracy","custom_eval_name":"loser-eval","type":"OBSERVATION_SPAN_TYPE","value":"LLM"}]`)
		if _, err := StampResourceAttrs(ctx, v.a, v.key, td, v.result); err != nil {
			t.Errorf("loser stamp: %v", err)
		}
		got = getStrAttr(attrs, "fi.project_version_id")
	}()
	for v.f.count(`SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock' AND wait_event = 'transactionid'`) == 0 {
		if ctx.Err() != nil {
			t.Fatal("the losing stamp never reached the conflicting insert")
		}
		time.Sleep(20 * time.Millisecond)
	}
	if err := tx.Commit(ctx); err != nil {
		t.Fatal(err)
	}
	wg.Wait()
	if got != "" {
		t.Fatalf("losing project stamped %q", got)
	}
	if n := v.f.count(`SELECT count(*) FROM tracer_custom_eval_config WHERE project_id=$1`, loser); n != 0 {
		t.Fatalf("losing project kept %d orphaned custom eval configs, want 0", n)
	}
}

func TestPostgresProjectVersionEvalTagsConcurrentCreate(t *testing.T) {
	v := newVersionAuth(t)
	v.f.exec(evalTagsSchema)
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()

	project := v.newProject("experiment")
	insertEvalTemplate(v.f, "factual_accuracy", nil, nil, "system", false)
	rawTags := `[{"eval_name":"factual_accuracy","custom_eval_name":"burst-eval","type":"OBSERVATION_SPAN_TYPE","value":"LLM","mapping":{"input":"input.value"}}]`

	const n = 8
	got := make([]string, n)
	var wg sync.WaitGroup
	for i := range got {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			td := ptrace.NewTraces()
			attrs := versionResource(td, project, "", "burst-evals")
			attrs.PutStr("eval_tags", rawTags)
			if _, err := StampResourceAttrs(ctx, v.a, v.key, td, v.result); err != nil {
				t.Errorf("goroutine %d stamp: %v", i, err)
				return
			}
			got[i] = getStrAttr(attrs, "fi.project_version_id")
		}(i)
	}
	wg.Wait()
	for i, id := range got {
		if id == "" || id != got[0] {
			t.Fatalf("goroutine %d stamped %q, want %q", i, id, got[0])
		}
	}
	if rows := v.f.count(`SELECT count(*) FROM tracer_project_version WHERE project_id=$1`, project); rows != 1 {
		t.Fatalf("created %d project versions, want 1", rows)
	}
	if cfgs := v.f.count(`SELECT count(*) FROM tracer_custom_eval_config WHERE project_id=$1`, project); cfgs != 1 {
		t.Fatalf("created %d custom eval configs, want 1", cfgs)
	}
	tags := readVersionEvalTags(t, v.f, got[0])
	if len(tags) != 1 || tags[0]["type"] != "OBSERVATION_SPAN_TYPE" || tags[0]["value"] != "LLM" {
		t.Fatalf("burst eval_tags = %#v, want 1 LLM tag", tags)
	}
}

func TestPostgresProjectVersionEvalTagsEmptySkipsEvalTables(t *testing.T) {
	// Intentionally omits evalTagsSchema to verify empty/absent eval_tags execute zero queries on eval tables.
	v := newVersionAuth(t)
	ctx := context.Background()
	project := v.newProject("experiment")

	for i, raw := range []string{"", "[]", "null"} {
		td := ptrace.NewTraces()
		attrs := versionResource(td, project, "", "empty-"+string(rune('a'+i)))
		attrs.PutStr("eval_tags", raw)
		if _, err := StampResourceAttrs(ctx, v.a, v.key, td, v.result); err != nil {
			t.Fatalf("empty case %q: %v", raw, err)
		}
		verID := getStrAttr(attrs, "fi.project_version_id")
		if verID == "" {
			t.Fatalf("empty case %q left version unstamped", raw)
		}
		if tags := readVersionEvalTags(t, v.f, verID); len(tags) != 0 {
			t.Fatalf("empty case %q stored %#v, want []", raw, tags)
		}
	}
}
