package models

import "testing"

func TestInternalServiceIdentityLifecycle(t *testing.T) {
	rc := AcquireRequestContext()
	if rc.RequestOrigin() != "" {
		t.Fatal("new request has service origin")
	}
	rc.InternalService = &InternalServiceIdentity{OrgID: "org-one", WorkspaceID: "workspace-one"}
	if rc.RequestOrigin() != "fa_internal_service" {
		t.Fatal("validated identity lacks service origin")
	}
	clone := rc.CloneRequest()
	if clone.InternalService == nil || clone.InternalService.WorkspaceID != "workspace-one" || clone.InternalService == rc.InternalService {
		t.Fatal("clone must own a copy of its service identity")
	}
	clone.Release()
	rc.Release()
	// Release must clear authority before the object re-enters the pool.
	// No acquisition occurs between Release and this check.
	if rc.InternalService != nil || rc.RequestOrigin() != "" {
		t.Fatal("released context retained service authority")
	}
}
