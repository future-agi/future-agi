package mcp

import (
	"context"
	"encoding/json"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/contracts/generated"
	"github.com/futureagi/agentcc-gateway/internal/contracts/schematest"
)

// Held approval records and their mcp-approval-v1 wire JSON must carry
// end_user when the call acts for an admitted end user, and omit it when
// unbound.

func TestApprovalRecordCarriesEndUserWhenBound(t *testing.T) {
	f := endUserFixture(t)
	ctx := context.Background()

	id, argsHash := f.pendingApproval(t, f.callAs(t, "cust_x", "mail__send", endUserArgs, ""))

	recs, err := f.approval.List(ctx, f.principal.OrgID, "pending")
	if err != nil {
		t.Fatal(err)
	}
	if len(recs) != 1 || recs[0].ID != id {
		t.Fatalf("pending list = %+v, want single approval %q", recs, id)
	}
	if recs[0].EndUser != "cust_x" {
		t.Fatalf("List record EndUser = %q, want cust_x", recs[0].EndUser)
	}

	got, err := f.approval.Get(ctx, f.principal.OrgID, id)
	if err != nil {
		t.Fatal(err)
	}
	if got.EndUser != "cust_x" {
		t.Fatalf("Get record EndUser = %q, want cust_x", got.EndUser)
	}

	raw, err := json.Marshal(got)
	if err != nil {
		t.Fatal(err)
	}
	var wire map[string]any
	if err := json.Unmarshal(raw, &wire); err != nil {
		t.Fatal(err)
	}
	if wire["end_user"] != "cust_x" {
		t.Fatalf("wire approval end_user = %#v, want cust_x", wire["end_user"])
	}
	if errs := schematest.ValidateDef(t, "../agentcc-admin.schema.json", "MCPApproval", got); len(errs) > 0 {
		t.Fatalf("bound approval violates MCPApproval contract: %v", errs)
	}
	var dto generated.MCPApproval
	if err := json.Unmarshal(raw, &dto); err != nil {
		t.Fatal(err)
	}
	if dto.EndUser == nil || *dto.EndUser != "cust_x" {
		t.Fatalf("generated.MCPApproval.EndUser = %v, want cust_x", dto.EndUser)
	}

	decided, err := f.approval.Decide(ctx, id, ApprovalDecision{
		OrgID:    f.principal.OrgID,
		Decision: "approve",
		Actor:    "synthetic-admin",
		ArgsHash: argsHash,
	})
	if err != nil {
		t.Fatal(err)
	}
	if decided.EndUser != "cust_x" {
		t.Fatalf("Decide record EndUser = %q, want cust_x", decided.EndUser)
	}
	if errs := schematest.ValidateDef(t, "../agentcc-admin.schema.json", "MCPApproval", decided); len(errs) > 0 {
		t.Fatalf("decided approval violates MCPApproval contract: %v", errs)
	}

	polled, err := f.approval.Poll(ctx, id, f.principal, decided.VirtualServerID)
	if err != nil {
		t.Fatal(err)
	}
	if polled.EndUser != "cust_x" {
		t.Fatalf("Poll record EndUser = %q, want cust_x", polled.EndUser)
	}
}

func TestApprovalRecordOmitsEndUserWhenUnbound(t *testing.T) {
	f := endUserFixture(t)
	ctx := context.Background()

	id, _ := f.pendingApproval(t, f.callAs(t, "", "mail__send", endUserArgs, ""))

	recs, err := f.approval.List(ctx, f.principal.OrgID, "pending")
	if err != nil {
		t.Fatal(err)
	}
	if len(recs) != 1 || recs[0].ID != id {
		t.Fatalf("pending list = %+v, want single approval %q", recs, id)
	}
	if recs[0].EndUser != "" {
		t.Fatalf("List record EndUser = %q, want empty", recs[0].EndUser)
	}

	got, err := f.approval.Get(ctx, f.principal.OrgID, id)
	if err != nil {
		t.Fatal(err)
	}
	if got.EndUser != "" {
		t.Fatalf("Get record EndUser = %q, want empty", got.EndUser)
	}

	raw, err := json.Marshal(got)
	if err != nil {
		t.Fatal(err)
	}
	var wire map[string]any
	if err := json.Unmarshal(raw, &wire); err != nil {
		t.Fatal(err)
	}
	if _, present := wire["end_user"]; present {
		t.Fatalf("wire approval unexpectedly included end_user: %#v", wire["end_user"])
	}
	if errs := schematest.ValidateDef(t, "../agentcc-admin.schema.json", "MCPApproval", got); len(errs) > 0 {
		t.Fatalf("unbound approval violates MCPApproval contract: %v", errs)
	}
	var dto generated.MCPApproval
	if err := json.Unmarshal(raw, &dto); err != nil {
		t.Fatal(err)
	}
	if dto.EndUser != nil {
		t.Fatalf("generated.MCPApproval.EndUser = %q, want nil", *dto.EndUser)
	}
}
