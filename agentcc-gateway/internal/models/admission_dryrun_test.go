package models

import "testing"

func TestAdmissionDryRunSurvivesCopiesAndClearsOnRelease(t *testing.T) {
	rc := AcquireRequestContext()
	probe := &AdmissionDryRun{Choices: AdmissionChoices{PolicyVariant: "candidate"}}
	rc.Flags.AdmissionDryRun = probe
	rc.Request = &ChatCompletionRequest{Model: "vendor/model"}
	clone := rc.CloneRequest()
	if clone.Flags.AdmissionDryRun != probe || rc.Snapshot().Flags.AdmissionDryRun != probe {
		t.Fatal("a copied request lost its no-side-effects mark")
	}
	calls := 0
	rc.AddFinalizer(func() { calls++ })
	clone.AddFinalizer(func() { calls++ })
	rc.RunFinalizers()
	clone.RunFinalizers()
	clone.Release()
	rc.Release()
	if calls != 0 {
		t.Fatalf("dry-run finalizers ran %d times", calls)
	}
	fresh := AcquireRequestContext()
	defer fresh.Release()
	if fresh.Flags.AdmissionDryRun != nil {
		t.Fatal("pooled request retained its dry-run mark")
	}
	fresh.AddFinalizer(func() { calls++ })
	fresh.RunFinalizers()
	if calls != 1 {
		t.Fatal("ordinary request finalizers stopped working")
	}
}
