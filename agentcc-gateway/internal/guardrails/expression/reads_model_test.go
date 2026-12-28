package expression

import "testing"

func TestReadsModel(t *testing.T) {
	for rule, want := range map[string]bool{
		`request.model == "first"`:                             true,
		`!(request . model in ["a", "b"])`:                     true,
		`request.user == "a" && (len(request.model) > 3)`:      true,
		`"a" == request.model`:                                 true,
		`request contains "first"`:                             true,
		`len(request) > 3 || true`:                             true,
		`has(request)`:                                         true,
		`"x" in [request.model]`:                               true,
		`request`:                                              true,
		`request.messages[0].content contains "request.model"`: false,
		`request.stream`:                                       false,
		`metadata.request.model == "first"`:                    false,
		`metadata.request == "first"`:                          false,
		`metadata.model == "request"`:                          false,
		`response.model == "first"`:                            false,
		`request.models == "first"`:                            false,
		`requests.model == "first"`:                            false,
		`len(request.messages) > 0`:                            false,
		`request.`:                                             false,
		``:                                                     false,
	} {
		if got := New("models", map[string]interface{}{"expression": rule}).ReadsModel(); got != want {
			t.Errorf("%s: %v, want %v", rule, got, want)
		}
	}
	if New("models", nil).ReadsModel() {
		t.Error("a check without a rule reads the model")
	}
}
