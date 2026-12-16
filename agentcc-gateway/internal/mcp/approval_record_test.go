package mcp

import (
	"context"
	"testing"
)

func TestToolCallRecordReferencesOnlyPendingApprovals(t *testing.T) {
	f := newSendFixture(t)
	sink := new(recordSink)
	deps := *f.Deps()
	deps.Events = sink.add
	f.SetDeps(deps)

	checkRecord := func(t *testing.T, outcome, code, wantID string) {
		t.Helper()
		rec := sink.only(t)
		if rec.Outcome != outcome || rec.ErrorCode != code {
			t.Fatalf("record outcome/code = %q/%q, want %q/%q", rec.Outcome, rec.ErrorCode, outcome, code)
		}
		if wantID == "" {
			if _, present := wireRecord(t, rec)["approval_id"]; rec.ApprovalID != "" || present {
				t.Fatal("approval_id must be absent from an unheld call's record")
			}
			return
		}
		if rec.ApprovalID != wantID {
			t.Fatalf("record ApprovalID (%d bytes) does not match refusal metadata approval_id (%d bytes)", len(rec.ApprovalID), len(wantID))
		}
		if wireRecord(t, rec)["approval_id"] != wantID {
			t.Fatal("wire record approval_id does not match refusal metadata")
		}
	}

	const tool, args = "mail__send", `{"subject":"weekly"}`
	id, argsHash := f.pendingApproval(t, f.callRaw(t, tool, args, ""))
	t.Run("fresh_hold", func(t *testing.T) {
		checkRecord(t, OutcomeDenied, "approval_required", id)
	})
	t.Run("pending_retry", func(t *testing.T) {
		sink.reset()
		retryID, _ := f.pendingApproval(t, f.callRaw(t, tool, args, id))
		if retryID != id {
			t.Fatal("retry did not return the original pending approval")
		}
		checkRecord(t, OutcomeDenied, "approval_required", retryID)
	})
	t.Run("allowed", func(t *testing.T) {
		sink.reset()
		f.callRaw(t, "mail__peek", args, "")
		checkRecord(t, OutcomeSuccess, "", "")
	})
	t.Run("approval_mismatch", func(t *testing.T) {
		sink.reset()
		f.callRaw(t, tool, `{"subject":"changed"}`, id)
		checkRecord(t, OutcomeDenied, "approval_mismatch", id)
	})
	t.Run("approval_mismatch_invalid_id", func(t *testing.T) {
		sink.reset()
		f.callRaw(t, tool, args, "")
		// Malformed retry id must never leak "invalid" into ApprovalID.
		d := approvalMismatch("invalid", "malformed")
		if d.heldApprovalID != "" {
			t.Fatalf("approvalMismatch(\"invalid\") set heldApprovalID=%q, want empty", d.heldApprovalID)
		}
	})
	t.Run("approval_unavailable", func(t *testing.T) {
		sink.reset()
		unavailable := deps
		unavailable.Approvals = NewApprovalManager(nil, f.approval.codec, nil)
		f.SetDeps(unavailable)
		t.Cleanup(func() { f.SetDeps(deps) })
		f.callRaw(t, tool, args, id)
		checkRecord(t, OutcomeDenied, CodePolicyUnavailable, "")
	})
	t.Run("other_denial", func(t *testing.T) {
		sink.reset()
		f.callAs(t, "cust_x", tool, args, id)
		checkRecord(t, OutcomeDenied, CodeEndUserIdentityRequired, "")
	})
	t.Run("approved_retry", func(t *testing.T) {
		sink.reset()
		decision := ApprovalDecision{OrgID: f.principal.OrgID, Decision: "approve", Actor: "synthetic-admin", ArgsHash: argsHash}
		if _, err := f.approval.Decide(context.Background(), id, decision); err != nil {
			t.Fatal(err)
		}
		f.callRaw(t, tool, args, id)
		checkRecord(t, OutcomeSuccess, "", "")
	})
	t.Run("used_retry_records_approval_id", func(t *testing.T) {
		sink.reset()
		f.callRaw(t, tool, args, id)
		checkRecord(t, OutcomeDenied, "approval_mismatch", id)
	})
	t.Run("denied_retry_records_approval_id", func(t *testing.T) {
		sink.reset()
		deniedID, deniedHash := f.pendingApproval(t, f.callRaw(t, tool, `{"subject":"deny-me"}`, ""))
		decision := ApprovalDecision{OrgID: f.principal.OrgID, Decision: "deny", Actor: "synthetic-admin", ArgsHash: deniedHash}
		if _, err := f.approval.Decide(context.Background(), deniedID, decision); err != nil {
			t.Fatal(err)
		}
		sink.reset()
		f.callRaw(t, tool, `{"subject":"deny-me"}`, deniedID)
		checkRecord(t, OutcomeDenied, "approval_mismatch", deniedID)
	})
}
