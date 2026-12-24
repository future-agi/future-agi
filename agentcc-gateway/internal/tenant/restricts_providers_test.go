package tenant

import (
	"reflect"
	"testing"
)

// Every field of the data policy, set alone, makes RestrictsProviders true. A
// field it does not read would be a rule that no endpoint but chat checks.
func TestRestrictsProvidersReadsEveryDataPolicyField(t *testing.T) {
	fields := reflect.TypeFor[DataPolicyConfig]()
	for i := range fields.NumField() {
		t.Run(fields.Field(i).Name, func(t *testing.T) {
			var policy DataPolicyConfig
			switch f := reflect.ValueOf(&policy).Elem().Field(i); f.Kind() {
			case reflect.Bool:
				f.SetBool(true)
			case reflect.String:
				f.SetString("deny")
			case reflect.Slice:
				f.Set(reflect.ValueOf([]string{"eu"}))
			default:
				t.Fatalf("add a value for a field of kind %s", f.Kind())
			}
			if !(&OrgConfig{Routing: &RoutingConfig{DataPolicy: &policy}}).RestrictsProviders() {
				t.Error("the field alone is not read as a rule on providers")
			}
		})
	}
	if (&OrgConfig{Routing: &RoutingConfig{DataPolicy: &DataPolicyConfig{DataCollection: "allow"}, ProviderLock: &ProviderLockConfig{}}}).RestrictsProviders() {
		t.Error("a policy that asks for nothing is read as a rule")
	}
}
