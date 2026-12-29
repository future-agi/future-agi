package models

import (
	"slices"
	"testing"
)

// OME-1005: RoutedModel, the model a routing override sent a request to,
// is per request: a pooled context never carries one into the next
// request, and an async job's clone keeps it, so its pipeline judges and
// books the same names the request did.
func TestOME1005RoutedModelLifecycle(t *testing.T) {
	rc := AcquireRequestContext()
	rc.Model, rc.RoutedModel = "old", "new"
	if got := rc.PolicyModels(); !slices.Equal(got, []string{"old", "new"}) {
		t.Errorf("PolicyModels = %q, want both names", got)
	}
	if got := rc.SpendModel(); got != "new" {
		t.Errorf("SpendModel = %q, want the routed model", got)
	}
	cp := rc.CloneRequest()
	if cp.RoutedModel != "new" || !slices.Equal(cp.PolicyModels(), []string{"old", "new"}) || cp.SpendModel() != "new" {
		t.Errorf("clone: RoutedModel %q PolicyModels %q SpendModel %q, want the request's", cp.RoutedModel, cp.PolicyModels(), cp.SpendModel())
	}
	cp.Release()
	rc.Release()

	next := AcquireRequestContext()
	defer next.Release()
	next.Model = "direct"
	if next.RoutedModel != "" || !slices.Equal(next.PolicyModels(), []string{"direct"}) || next.SpendModel() != "direct" {
		t.Errorf("pooled context: RoutedModel %q PolicyModels %q SpendModel %q, want none carried over", next.RoutedModel, next.PolicyModels(), next.SpendModel())
	}
	next.RoutedModel = "direct"
	if got := next.PolicyModels(); !slices.Equal(got, []string{"direct"}) {
		t.Errorf("PolicyModels with RoutedModel equal to Model = %q, want one name", got)
	}
}
