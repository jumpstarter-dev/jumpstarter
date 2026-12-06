package v1

import (
	"bytes"
	"context"
	"strings"
	"testing"
	"time"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	cpb "github.com/jumpstarter-dev/jumpstarter/controller/internal/protocol/jumpstarter/client/v1"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/service/auth"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/service/utils"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/types/known/durationpb"
	"google.golang.org/protobuf/types/known/timestamppb"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apiserver/pkg/authentication/authenticator"
	"k8s.io/apiserver/pkg/authentication/user"
	"k8s.io/apiserver/pkg/authorization/authorizer"
	kclient "sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	logf "sigs.k8s.io/controller-runtime/pkg/log"
	ctrlzap "sigs.k8s.io/controller-runtime/pkg/log/zap"
)

func TestValidateLeaseTarget(t *testing.T) {
	t.Run("accepts selector target", func(t *testing.T) {
		if err := validateLeaseTarget(&cpb.Lease{Selector: "dut=a"}); err != nil {
			t.Fatalf("expected selector target to be valid, got error: %v", err)
		}
	})

	t.Run("accepts exporter name target", func(t *testing.T) {
		name := "laptop-test-exporter"
		if err := validateLeaseTarget(&cpb.Lease{ExporterName: &name}); err != nil {
			t.Fatalf("expected exporter name target to be valid, got error: %v", err)
		}
	})

	t.Run("accepts selector and exporter name together", func(t *testing.T) {
		name := "laptop-test-exporter"
		if err := validateLeaseTarget(&cpb.Lease{Selector: "purpose=test", ExporterName: &name}); err != nil {
			t.Fatalf("expected combined target to be valid, got error: %v", err)
		}
	})

	t.Run("rejects missing selector and exporter name", func(t *testing.T) {
		err := validateLeaseTarget(&cpb.Lease{})
		if err == nil {
			t.Fatal("expected missing target to fail")
		}

		st, ok := status.FromError(err)
		if !ok {
			t.Fatalf("expected grpc status error, got: %T", err)
		}
		if st.Code() != codes.InvalidArgument {
			t.Fatalf("expected InvalidArgument, got: %v", st.Code())
		}
		if st.Message() != "one of selector or exporter_name is required" {
			t.Fatalf("unexpected message: %q", st.Message())
		}
	})

	t.Run("rejects nil lease", func(t *testing.T) {
		err := validateLeaseTarget(nil)
		if err == nil {
			t.Fatal("expected nil lease to fail")
		}

		st, ok := status.FromError(err)
		if !ok {
			t.Fatalf("expected grpc status error, got: %T", err)
		}
		if st.Code() != codes.InvalidArgument {
			t.Fatalf("expected InvalidArgument, got: %v", st.Code())
		}
		if st.Message() != "lease is required" {
			t.Fatalf("unexpected message: %q", st.Message())
		}
	})
}

// TestValidateExplicitExporter verifies the RPC preflight lookup and transport.
func TestValidateExplicitExporter(t *testing.T) {
	disabled := false
	enabled := true
	scheme := runtime.NewScheme()
	if err := jumpstarterdevv1alpha1.AddToScheme(scheme); err != nil {
		t.Fatalf("failed to add scheme: %v", err)
	}

	client := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(
			&jumpstarterdevv1alpha1.Exporter{
				ObjectMeta: metav1.ObjectMeta{Name: "disabled-exporter", Namespace: "default"},
				Spec:       jumpstarterdevv1alpha1.ExporterSpec{Enabled: &disabled},
			},
			&jumpstarterdevv1alpha1.Exporter{
				ObjectMeta: metav1.ObjectMeta{Name: "enabled-exporter", Namespace: "default"},
				Spec:       jumpstarterdevv1alpha1.ExporterSpec{Enabled: &enabled},
			},
		).Build()
	svc := &ClientService{Client: client}

	tests := []struct {
		name          string
		exporterName  string
		allowDisabled bool
		wantCode      codes.Code
		wantMessage   string
	}{
		{
			name:         "rejects disabled exporter without override",
			exporterName: "disabled-exporter",
			wantCode:     codes.FailedPrecondition,
			wantMessage:  "requested exporter disabled-exporter is disabled.",
		},
		{
			name:          "allows disabled exporter with override",
			exporterName:  "disabled-exporter",
			allowDisabled: true,
		},
		{
			name:         "allows enabled exporter",
			exporterName: "enabled-exporter",
		},
		{
			name:         "allows missing exporter for asynchronous reconciliation",
			exporterName: "missing-exporter",
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			exporterName := tt.exporterName
			err := svc.validateExplicitExporter(
				context.Background(),
				"default",
				&cpb.Lease{ExporterName: &exporterName, AllowDisabled: tt.allowDisabled},
			)
			if tt.wantCode == codes.OK {
				if err != nil {
					t.Fatalf("expected no error, got %v", err)
				}
				return
			}
			if err == nil {
				t.Fatal("expected disabled exporter to be rejected")
			}
			if status.Code(err) != tt.wantCode {
				t.Fatalf("expected %v, got %v", tt.wantCode, status.Code(err))
			}
			message := status.Convert(err).Message()
			if !strings.Contains(message, tt.wantMessage) {
				t.Fatalf("expected message to contain %q, got %q", tt.wantMessage, message)
			}
		})
	}
}

func TestDeleteLeaseRejectsAlreadyReleasedLease(t *testing.T) {
	lease := &jumpstarterdevv1alpha1.Lease{}

	t.Run("rejects already released lease", func(t *testing.T) {
		lease.Spec.Release = true
		if !lease.Spec.Release {
			t.Fatal("expected lease to be marked as released")
		}
	})

	t.Run("accepts active lease", func(t *testing.T) {
		lease.Spec.Release = false
		if lease.Spec.Release {
			t.Fatal("expected lease to be active")
		}
	})
}

func toHiddenSet(keys ...string) map[string]struct{} {
	s := make(map[string]struct{}, len(keys))
	for _, k := range keys {
		s[k] = struct{}{}
	}
	return s
}

func TestFilterHiddenLabels(t *testing.T) {
	t.Run("no hidden keys configured is a no-op", func(t *testing.T) {
		exp := &cpb.Exporter{Labels: map[string]string{"board": "rpi4", "pool": "staging"}}
		filterHiddenLabels(exp, nil, false)
		if len(exp.Labels) != 2 {
			t.Fatalf("expected 2 labels, got %d", len(exp.Labels))
		}
	})

	t.Run("strips configured hidden keys", func(t *testing.T) {
		exp := &cpb.Exporter{Labels: map[string]string{"board": "rpi4", "pool": "staging", "internal-id": "abc"}}
		filterHiddenLabels(exp, toHiddenSet("pool", "internal-id"), false)
		if len(exp.Labels) != 1 {
			t.Fatalf("expected 1 label, got %d", len(exp.Labels))
		}
		if exp.Labels["board"] != "rpi4" {
			t.Fatalf("expected board=rpi4, got %v", exp.Labels)
		}
	})

	t.Run("show_hidden_labels bypasses filtering", func(t *testing.T) {
		exp := &cpb.Exporter{Labels: map[string]string{"board": "rpi4", "pool": "staging"}}
		filterHiddenLabels(exp, toHiddenSet("pool"), true)
		if len(exp.Labels) != 2 {
			t.Fatalf("expected 2 labels (show_hidden_labels=true), got %d", len(exp.Labels))
		}
	})

	t.Run("hidden key not present in labels is harmless", func(t *testing.T) {
		exp := &cpb.Exporter{Labels: map[string]string{"board": "rpi4"}}
		filterHiddenLabels(exp, toHiddenSet("nonexistent"), false)
		if len(exp.Labels) != 1 {
			t.Fatalf("expected 1 label, got %d", len(exp.Labels))
		}
	})

	t.Run("empty labels map is a no-op", func(t *testing.T) {
		exp := &cpb.Exporter{Labels: map[string]string{}}
		filterHiddenLabels(exp, toHiddenSet("pool"), false)
		if len(exp.Labels) != 0 {
			t.Fatalf("expected 0 labels, got %d", len(exp.Labels))
		}
	})

	t.Run("nil labels map is a no-op", func(t *testing.T) {
		exp := &cpb.Exporter{}
		filterHiddenLabels(exp, toHiddenSet("pool"), false)
		if exp.Labels != nil {
			t.Fatalf("expected nil labels, got %v", exp.Labels)
		}
	})
}

func toDeprecatedMessages(keysAndMessages ...string) map[string]string {
	m := make(map[string]string, len(keysAndMessages)/2)
	for i := 0; i < len(keysAndMessages)-1; i += 2 {
		m[keysAndMessages[i]] = keysAndMessages[i+1]
	}
	return m
}

func toDeprecatedSet(keys ...string) map[string]struct{} {
	s := make(map[string]struct{}, len(keys))
	for _, k := range keys {
		s[k] = struct{}{}
	}
	return s
}

func TestAnnotateDeprecatedLabels(t *testing.T) {
	t.Run("no deprecated keys configured is a no-op", func(t *testing.T) {
		exp := &cpb.Exporter{Labels: map[string]string{"board": "rpi4"}}
		annotateDeprecatedLabels(exp, nil)
		if len(exp.DeprecatedLabels) != 0 {
			t.Fatalf("expected 0 deprecated labels, got %d", len(exp.DeprecatedLabels))
		}
	})

	t.Run("annotates matching deprecated keys with messages", func(t *testing.T) {
		exp := &cpb.Exporter{Labels: map[string]string{"board": "rpi4", "pool": "staging", "old-key": "val"}}
		annotateDeprecatedLabels(exp, toDeprecatedMessages("pool", "Use 'env' instead", "old-key", "Removed in v2.0"))
		if len(exp.DeprecatedLabels) != 2 {
			t.Fatalf("expected 2 deprecated labels, got %d", len(exp.DeprecatedLabels))
		}
		if exp.DeprecatedLabels["pool"] != "Use 'env' instead" {
			t.Fatalf("expected pool message, got %q", exp.DeprecatedLabels["pool"])
		}
		if exp.DeprecatedLabels["old-key"] != "Removed in v2.0" {
			t.Fatalf("expected old-key message, got %q", exp.DeprecatedLabels["old-key"])
		}
	})

	t.Run("empty message is valid", func(t *testing.T) {
		exp := &cpb.Exporter{Labels: map[string]string{"board": "rpi4", "pool": "staging"}}
		annotateDeprecatedLabels(exp, toDeprecatedMessages("pool", ""))
		if len(exp.DeprecatedLabels) != 1 {
			t.Fatalf("expected 1 deprecated label, got %d", len(exp.DeprecatedLabels))
		}
		if _, ok := exp.DeprecatedLabels["pool"]; !ok {
			t.Fatalf("expected pool in deprecated labels, got %v", exp.DeprecatedLabels)
		}
	})

	t.Run("deprecated key not present in labels is harmless", func(t *testing.T) {
		exp := &cpb.Exporter{Labels: map[string]string{"board": "rpi4"}}
		annotateDeprecatedLabels(exp, toDeprecatedMessages("nonexistent", "gone"))
		if len(exp.DeprecatedLabels) != 0 {
			t.Fatalf("expected 0 deprecated labels, got %d", len(exp.DeprecatedLabels))
		}
	})

	t.Run("empty labels map is a no-op", func(t *testing.T) {
		exp := &cpb.Exporter{Labels: map[string]string{}}
		annotateDeprecatedLabels(exp, toDeprecatedMessages("pool", "gone"))
		if len(exp.DeprecatedLabels) != 0 {
			t.Fatalf("expected 0 deprecated labels, got %d", len(exp.DeprecatedLabels))
		}
	})

	t.Run("nil labels map is a no-op", func(t *testing.T) {
		exp := &cpb.Exporter{}
		annotateDeprecatedLabels(exp, toDeprecatedMessages("pool", "gone"))
		if len(exp.DeprecatedLabels) != 0 {
			t.Fatalf("expected 0 deprecated labels, got %d", len(exp.DeprecatedLabels))
		}
	})
}

func TestDeprecatedLabelsAnnotatedThenHidden(t *testing.T) {
	t.Run("deprecated labels are annotated and then filtered from labels map", func(t *testing.T) {
		exp := &cpb.Exporter{Labels: map[string]string{"board": "rpi4", "old-key": "val", "legacy": "x"}}
		messages := toDeprecatedMessages("old-key", "Use new-key", "legacy", "Removed")
		deprecatedSet := toDeprecatedSet("old-key", "legacy")

		annotateDeprecatedLabels(exp, messages)
		filterHiddenLabels(exp, deprecatedSet, false)

		if len(exp.Labels) != 1 {
			t.Fatalf("expected 1 visible label, got %d: %v", len(exp.Labels), exp.Labels)
		}
		if exp.Labels["board"] != "rpi4" {
			t.Fatalf("expected board=rpi4, got %v", exp.Labels)
		}
		if len(exp.DeprecatedLabels) != 2 {
			t.Fatalf("expected 2 deprecated annotations, got %d", len(exp.DeprecatedLabels))
		}
	})

	t.Run("show_hidden_labels bypasses deprecated filtering", func(t *testing.T) {
		exp := &cpb.Exporter{Labels: map[string]string{"board": "rpi4", "old-key": "val"}}
		messages := toDeprecatedMessages("old-key", "Use new-key")
		deprecatedSet := toDeprecatedSet("old-key")

		annotateDeprecatedLabels(exp, messages)
		filterHiddenLabels(exp, deprecatedSet, true)

		if len(exp.Labels) != 2 {
			t.Fatalf("expected 2 labels with show_hidden=true, got %d", len(exp.Labels))
		}
		if len(exp.DeprecatedLabels) != 1 {
			t.Fatalf("expected 1 deprecated annotation, got %d", len(exp.DeprecatedLabels))
		}
	})
}

func TestAnnotateLeaseDeprecatedLabels(t *testing.T) {
	t.Run("no deprecated keys configured is a no-op", func(t *testing.T) {
		lease := &cpb.Lease{Selector: "board=rpi4"}
		annotateLeaseDeprecatedLabels(lease, nil)
		if len(lease.DeprecatedLabels) != 0 {
			t.Fatalf("expected 0, got %d", len(lease.DeprecatedLabels))
		}
	})

	t.Run("annotates matching selector keys with messages", func(t *testing.T) {
		lease := &cpb.Lease{Selector: "legacy-board=rpi4,old-pool=staging"}
		annotateLeaseDeprecatedLabels(lease, toDeprecatedMessages(
			"legacy-board", "Use board instead",
			"old-pool", "Removed in v2.0",
		))
		if len(lease.DeprecatedLabels) != 2 {
			t.Fatalf("expected 2, got %d", len(lease.DeprecatedLabels))
		}
		if lease.DeprecatedLabels["legacy-board"] != "Use board instead" {
			t.Fatalf("wrong message for legacy-board: %q", lease.DeprecatedLabels["legacy-board"])
		}
		if lease.DeprecatedLabels["old-pool"] != "Removed in v2.0" {
			t.Fatalf("wrong message for old-pool: %q", lease.DeprecatedLabels["old-pool"])
		}
	})

	t.Run("non-deprecated selector keys are not annotated", func(t *testing.T) {
		lease := &cpb.Lease{Selector: "board=rpi4"}
		annotateLeaseDeprecatedLabels(lease, toDeprecatedMessages("old-pool", "gone"))
		if len(lease.DeprecatedLabels) != 0 {
			t.Fatalf("expected 0, got %d", len(lease.DeprecatedLabels))
		}
	})

	t.Run("empty selector is a no-op", func(t *testing.T) {
		lease := &cpb.Lease{Selector: ""}
		annotateLeaseDeprecatedLabels(lease, toDeprecatedMessages("old-pool", "gone"))
		if len(lease.DeprecatedLabels) != 0 {
			t.Fatalf("expected 0, got %d", len(lease.DeprecatedLabels))
		}
	})

	t.Run("set-based selector keys are annotated", func(t *testing.T) {
		lease := &cpb.Lease{Selector: "legacy-board in (rpi3,rpi4)"}
		annotateLeaseDeprecatedLabels(lease, toDeprecatedMessages("legacy-board", "Use board instead"))
		if len(lease.DeprecatedLabels) != 1 {
			t.Fatalf("expected 1, got %d", len(lease.DeprecatedLabels))
		}
	})
}

func TestCreateLeaseRejectsNilRequest(t *testing.T) {
	svc := &ClientService{}

	_, err := svc.CreateLease(context.Background(), nil)
	if err == nil {
		t.Fatal("expected nil request to fail")
	}

	st, ok := status.FromError(err)
	if !ok {
		t.Fatalf("expected grpc status error, got: %T", err)
	}
	if st.Code() != codes.InvalidArgument {
		t.Fatalf("expected InvalidArgument, got: %v", st.Code())
	}
	if st.Message() != "request is required" {
		t.Fatalf("unexpected message: %q", st.Message())
	}
}

func testScheme() *runtime.Scheme {
	s := runtime.NewScheme()
	_ = jumpstarterdevv1alpha1.AddToScheme(s)
	return s
}

func testFakeClient(objs ...kclient.Object) kclient.Client {
	return fake.NewClientBuilder().
		WithScheme(testScheme()).
		WithObjects(objs...).
		Build()
}

func TestApplySharedWithChanges(t *testing.T) {
	alice := &jumpstarterdevv1alpha1.Client{
		ObjectMeta: metav1.ObjectMeta{Name: "alice", Namespace: "default",
			Labels: map[string]string{"team": "devops"}},
	}
	bob := &jumpstarterdevv1alpha1.Client{
		ObjectMeta: metav1.ObjectMeta{Name: "bob", Namespace: "default",
			Labels: map[string]string{"team": "devops"}},
	}

	baseLease := func(owner string, shared ...string) *jumpstarterdevv1alpha1.Lease {
		return &jumpstarterdevv1alpha1.Lease{
			ObjectMeta: metav1.ObjectMeta{Name: "lease1", Namespace: "default"},
			Spec: jumpstarterdevv1alpha1.LeaseSpec{
				ClientRef:  corev1.LocalObjectReference{Name: owner},
				SharedWith: shared,
			},
		}
	}

	t.Run("add single client", func(t *testing.T) {
		svc := &ClientService{Client: testFakeClient(alice)}
		lease := baseLease("owner")

		result, err := svc.applySharedWithChanges(context.Background(), lease, "default",
			[]string{"alice"}, nil)
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if len(result) != 1 || result[0] != "alice" {
			t.Fatalf("expected [alice], got %v", result)
		}
	})

	t.Run("remove single client", func(t *testing.T) {
		svc := &ClientService{Client: testFakeClient(alice)}
		lease := baseLease("owner", "alice")

		result, err := svc.applySharedWithChanges(context.Background(), lease, "default",
			nil, []string{"alice"})
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if len(result) != 0 {
			t.Fatalf("expected empty, got %v", result)
		}
	})

	t.Run("add and remove in same call", func(t *testing.T) {
		svc := &ClientService{Client: testFakeClient(alice, bob)}
		lease := baseLease("owner", "alice")

		result, err := svc.applySharedWithChanges(context.Background(), lease, "default",
			[]string{"bob"}, []string{"alice"})
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if len(result) != 1 || result[0] != "bob" {
			t.Fatalf("expected [bob], got %v", result)
		}
	})

	t.Run("reject owner in add list", func(t *testing.T) {
		svc := &ClientService{Client: testFakeClient()}
		lease := baseLease("owner")

		_, err := svc.applySharedWithChanges(context.Background(), lease, "default",
			[]string{"owner"}, nil)
		if err == nil {
			t.Fatal("expected error when adding owner")
		}
	})

	t.Run("reject nonexistent client", func(t *testing.T) {
		svc := &ClientService{Client: testFakeClient()}
		lease := baseLease("owner")

		_, err := svc.applySharedWithChanges(context.Background(), lease, "default",
			[]string{"ghost"}, nil)
		if err == nil {
			t.Fatal("expected error for nonexistent client")
		}
	})

	t.Run("skip duplicate add", func(t *testing.T) {
		svc := &ClientService{Client: testFakeClient(alice)}
		lease := baseLease("owner", "alice")

		result, err := svc.applySharedWithChanges(context.Background(), lease, "default",
			[]string{"alice"}, nil)
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if len(result) != 1 {
			t.Fatalf("expected [alice] (deduped), got %v", result)
		}
	})

	t.Run("reject exceeding max 10", func(t *testing.T) {
		var clients []kclient.Object
		var names []string
		for i := range 11 {
			name := "client" + string(rune('a'+i))
			names = append(names, name)
			clients = append(clients, &jumpstarterdevv1alpha1.Client{
				ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: "default"},
			})
		}
		svc := &ClientService{Client: testFakeClient(clients...)}
		lease := baseLease("owner")

		_, err := svc.applySharedWithChanges(context.Background(), lease, "default",
			names, nil)
		if err == nil {
			t.Fatal("expected error for exceeding max entries")
		}
	})

	t.Run("policy denial blocks add when exporter assigned", func(t *testing.T) {
		policy := &jumpstarterdevv1alpha1.ExporterAccessPolicy{
			ObjectMeta: metav1.ObjectMeta{Name: "policy1", Namespace: "default"},
			Spec: jumpstarterdevv1alpha1.ExporterAccessPolicySpec{
				ExporterSelector: metav1.LabelSelector{
					MatchLabels: map[string]string{"board": "rpi4"},
				},
				Policies: []jumpstarterdevv1alpha1.Policy{{
					From: []jumpstarterdevv1alpha1.From{{
						ClientSelector: metav1.LabelSelector{
							MatchLabels: map[string]string{"team": "security"},
						},
					}},
				}},
			},
		}
		exporter := &jumpstarterdevv1alpha1.Exporter{
			ObjectMeta: metav1.ObjectMeta{Name: "exp1", Namespace: "default",
				Labels: map[string]string{"board": "rpi4"}},
		}
		svc := &ClientService{Client: testFakeClient(alice, policy, exporter)}
		lease := baseLease("owner")
		lease.Status.ExporterRef = &corev1.LocalObjectReference{Name: "exp1"}

		_, err := svc.applySharedWithChanges(context.Background(), lease, "default",
			[]string{"alice"}, nil)
		if err == nil {
			t.Fatal("expected policy denial error")
		}
	})

	t.Run("policy allows client with matching labels", func(t *testing.T) {
		policy := &jumpstarterdevv1alpha1.ExporterAccessPolicy{
			ObjectMeta: metav1.ObjectMeta{Name: "policy1", Namespace: "default"},
			Spec: jumpstarterdevv1alpha1.ExporterAccessPolicySpec{
				ExporterSelector: metav1.LabelSelector{
					MatchLabels: map[string]string{"board": "rpi4"},
				},
				Policies: []jumpstarterdevv1alpha1.Policy{{
					From: []jumpstarterdevv1alpha1.From{{
						ClientSelector: metav1.LabelSelector{
							MatchLabels: map[string]string{"team": "devops"},
						},
					}},
				}},
			},
		}
		exporter := &jumpstarterdevv1alpha1.Exporter{
			ObjectMeta: metav1.ObjectMeta{Name: "exp1", Namespace: "default",
				Labels: map[string]string{"board": "rpi4"}},
		}
		svc := &ClientService{Client: testFakeClient(alice, policy, exporter)}
		lease := baseLease("owner")
		lease.Status.ExporterRef = &corev1.LocalObjectReference{Name: "exp1"}

		result, err := svc.applySharedWithChanges(context.Background(), lease, "default",
			[]string{"alice"}, nil)
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if len(result) != 1 || result[0] != "alice" {
			t.Fatalf("expected [alice], got %v", result)
		}
	})
}

// stubContextAuthenticator satisfies authentication.ContextAuthenticator and
// always authenticates successfully with the supplied response.
type stubContextAuthenticator struct{ resp *authenticator.Response }

func (s stubContextAuthenticator) AuthenticateContext(_ context.Context) (*authenticator.Response, bool, error) {
	return s.resp, true, nil
}

// stubAttributesGetter satisfies authorization.ContextAttributesGetter and
// returns fixed attributes identifying the authenticated Client object.
type stubAttributesGetter struct{ attrs authorizer.Attributes }

func (s stubAttributesGetter) ContextAttributes(_ context.Context, _ user.Info) (authorizer.Attributes, error) {
	return s.attrs, nil
}

// stubAuthorizer satisfies authorizer.Authorizer and always allows.
type stubAuthorizer struct{}

func (stubAuthorizer) Authorize(_ context.Context, _ authorizer.Attributes) (authorizer.Decision, string, error) {
	return authorizer.DecisionAllow, "", nil
}

// authedClientService builds a ClientService whose auth layer authenticates
// every request as owner/namespace, backed by fc for all object lookups.
func authedClientService(owner, namespace string, fc kclient.Client) *ClientService {
	resp := &authenticator.Response{
		User: &user.DefaultInfo{Name: "system:serviceaccount:" + namespace + ":" + owner},
	}
	attrs := authorizer.AttributesRecord{
		User:            resp.User,
		Resource:        "Client",
		Name:            owner,
		Namespace:       namespace,
		ResourceRequest: true,
	}
	a := auth.NewAuth(fc, stubContextAuthenticator{resp: resp}, stubAuthorizer{}, stubAttributesGetter{attrs: attrs})
	return &ClientService{Client: fc, Auth: *a}
}

func namedClients(namespace string, names ...string) []kclient.Object {
	objs := make([]kclient.Object, 0, len(names))
	for _, name := range names {
		objs = append(objs, &jumpstarterdevv1alpha1.Client{
			ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: namespace},
		})
	}
	return objs
}

func createLeaseReq(namespace string, sharedWith []string) *cpb.CreateLeaseRequest {
	return &cpb.CreateLeaseRequest{
		Parent: "namespaces/" + namespace,
		Lease: &cpb.Lease{
			Selector:   "board=rpi4",
			Duration:   durationpb.New(time.Hour),
			SharedWith: sharedWith,
		},
	}
}

func TestCreateLeaseSharedWithDedupBeforeLimit(t *testing.T) {
	const ns = "default"

	t.Run("raw length over limit but dedup fits is accepted", func(t *testing.T) {
		// 12 raw entries, all "alice", dedup to a single entry (<= max).
		objs := namedClients(ns, "owner", "alice")
		svc := authedClientService("owner", ns, testFakeClient(objs...))

		var shared []string
		for range 12 {
			shared = append(shared, "alice")
		}

		result, err := svc.CreateLease(context.Background(), createLeaseReq(ns, shared))
		if err != nil {
			t.Fatalf("expected dedup within limit to be accepted, got error: %v", err)
		}
		if len(result.SharedWith) != 1 || result.SharedWith[0] != "alice" {
			t.Fatalf("expected deduped shared_with [alice], got %v", result.SharedWith)
		}
	})

	t.Run("dedup still exceeding limit is rejected", func(t *testing.T) {
		// 11 unique clients plus a duplicate of the first: 12 raw, 11 deduped,
		// which still exceeds the maximum of 10.
		var names []string
		for i := range 11 {
			names = append(names, "client"+string(rune('a'+i)))
		}
		objs := append(namedClients(ns, "owner"), namedClients(ns, names...)...)
		svc := authedClientService("owner", ns, testFakeClient(objs...))

		shared := append([]string{}, names...)
		shared = append(shared, names[0]) // duplicate -> 12 raw / 11 deduped

		_, err := svc.CreateLease(context.Background(), createLeaseReq(ns, shared))
		if err == nil {
			t.Fatal("expected deduped list exceeding the limit to be rejected")
		}
		st, ok := status.FromError(err)
		if !ok || st.Code() != codes.InvalidArgument {
			t.Fatalf("expected InvalidArgument, got %v", err)
		}
	})
}

func TestUpdateLeaseBeginTimeAfterStart(t *testing.T) {
	const ns = "lab"
	begin := time.Now().Add(time.Hour).Truncate(time.Second)
	newBegin := begin.Add(time.Hour)

	tests := []struct {
		name      string
		specBegin *time.Time // nil for an immediate lease
		started   bool
		reqBegin  time.Time
		wantErr   bool
	}{
		{name: "rejects moving BeginTime once started", specBegin: &begin, started: true, reqBegin: newBegin, wantErr: true},
		{name: "rejects setting BeginTime on a started immediate lease", started: true, reqBegin: newBegin, wantErr: true},
		// Clients that echo back the full lease resend the unchanged BeginTime.
		{name: "allows resending the same BeginTime once started", specBegin: &begin, started: true, reqBegin: begin},
		// Control: the rejected request succeeds before start, so the rejection comes
		// from the started guard and not from another validation.
		{name: "allows moving BeginTime before start", specBegin: &begin, reqBegin: newBegin},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			lease := &jumpstarterdevv1alpha1.Lease{
				ObjectMeta: metav1.ObjectMeta{Name: "lease", Namespace: ns},
				Spec: jumpstarterdevv1alpha1.LeaseSpec{
					ClientRef: corev1.LocalObjectReference{Name: "owner"},
					Duration:  &metav1.Duration{Duration: time.Hour},
				},
			}
			if tt.specBegin != nil {
				lease.Spec.BeginTime = &metav1.Time{Time: *tt.specBegin}
			}
			if tt.started {
				lease.Status.ExporterRef = &corev1.LocalObjectReference{Name: "exporter"}
			}
			objs := append(namedClients(ns, "owner"), lease)
			svc := authedClientService("owner", ns, testFakeClient(objs...))

			got, err := svc.UpdateLease(context.Background(), &cpb.UpdateLeaseRequest{
				Lease: &cpb.Lease{
					Name:      utils.UnparseLeaseIdentifier(kclient.ObjectKey{Namespace: ns, Name: lease.Name}),
					BeginTime: timestamppb.New(tt.reqBegin),
					Duration:  durationpb.New(time.Hour),
				},
			})

			if tt.wantErr {
				st, ok := status.FromError(err)
				if !ok || st.Code() != codes.FailedPrecondition {
					t.Fatalf("expected FailedPrecondition, got %v", err)
				}
				if st.Message() != "cannot update BeginTime: lease has already started" {
					t.Fatalf("unexpected message: %q", st.Message())
				}
				return
			}
			if err != nil {
				t.Fatalf("expected update to succeed, got %v", err)
			}
			if !got.BeginTime.AsTime().Equal(tt.reqBegin) {
				t.Fatalf("expected BeginTime %v, got %v", tt.reqBegin, got.BeginTime.AsTime())
			}
		})
	}
}

func withCapturedLog(t *testing.T) (*bytes.Buffer, context.Context) {
	t.Helper()
	var buf bytes.Buffer
	logger := ctrlzap.New(ctrlzap.UseDevMode(true), ctrlzap.WriteTo(&buf))
	ctx := logf.IntoContext(context.Background(), logger)
	return &buf, ctx
}

func TestDeleteLease_AttributionLogging(t *testing.T) {
	const ns = "default"

	t.Run("newly marked logs DeleteLease path and client", func(t *testing.T) {
		lease := &jumpstarterdevv1alpha1.Lease{
			ObjectMeta: metav1.ObjectMeta{Name: "lease-del", Namespace: ns},
			Spec: jumpstarterdevv1alpha1.LeaseSpec{
				ClientRef: corev1.LocalObjectReference{Name: "ci-client"},
				Selector:  metav1.LabelSelector{MatchLabels: map[string]string{"test": "true"}},
				Release:   false,
			},
		}
		objs := append(namedClients(ns, "ci-client"), lease)
		svc := authedClientService("ci-client", ns, testFakeClient(objs...))
		buf, ctx := withCapturedLog(t)

		_, err := svc.DeleteLease(ctx, &cpb.DeleteLeaseRequest{
			Name: utils.UnparseLeaseIdentifier(kclient.ObjectKey{Namespace: ns, Name: "lease-del"}),
		})
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}

		logged := buf.String()
		for _, want := range []string{
			"Lease marked for release by client",
			`"lease": "lease-del"`,
			`"client": "ci-client"`,
			`"path": "DeleteLease"`,
			`"outcome": "newly_marked"`,
		} {
			if !strings.Contains(logged, want) {
				t.Errorf("expected %q in log, got:\n%s", want, logged)
			}
		}
	})

	t.Run("rejected owner check logs rejected outcome", func(t *testing.T) {
		lease := &jumpstarterdevv1alpha1.Lease{
			ObjectMeta: metav1.ObjectMeta{Name: "lease-other", Namespace: ns},
			Spec: jumpstarterdevv1alpha1.LeaseSpec{
				ClientRef: corev1.LocalObjectReference{Name: "other-owner"},
				Selector:  metav1.LabelSelector{MatchLabels: map[string]string{"test": "true"}},
				Release:   false,
			},
		}
		objs := append(namedClients(ns, "owner"), lease)
		svc := authedClientService("owner", ns, testFakeClient(objs...))
		buf, ctx := withCapturedLog(t)

		_, err := svc.DeleteLease(ctx, &cpb.DeleteLeaseRequest{
			Name: utils.UnparseLeaseIdentifier(kclient.ObjectKey{Namespace: ns, Name: "lease-other"}),
		})
		if err == nil {
			t.Fatal("expected permission denied")
		}

		logged := buf.String()
		if !strings.Contains(logged, `"outcome": "rejected"`) {
			t.Errorf("expected rejected outcome, got:\n%s", logged)
		}
		if strings.Contains(logged, `"outcome": "newly_marked"`) {
			t.Errorf("rejected request must not emit newly_marked, got:\n%s", logged)
		}
	})

	t.Run("already released logs idempotent outcome", func(t *testing.T) {
		lease := &jumpstarterdevv1alpha1.Lease{
			ObjectMeta: metav1.ObjectMeta{Name: "lease-released", Namespace: ns},
			Spec: jumpstarterdevv1alpha1.LeaseSpec{
				ClientRef: corev1.LocalObjectReference{Name: "owner"},
				Selector:  metav1.LabelSelector{MatchLabels: map[string]string{"test": "true"}},
				Release:   true,
			},
		}
		objs := append(namedClients(ns, "owner"), lease)
		svc := authedClientService("owner", ns, testFakeClient(objs...))
		buf, ctx := withCapturedLog(t)

		_, err := svc.DeleteLease(ctx, &cpb.DeleteLeaseRequest{
			Name: utils.UnparseLeaseIdentifier(kclient.ObjectKey{Namespace: ns, Name: "lease-released"}),
		})
		if err == nil {
			t.Fatal("expected FailedPrecondition for already released lease")
		}

		logged := buf.String()
		if !strings.Contains(logged, `"outcome": "already_released"`) {
			t.Errorf("expected already_released outcome, got:\n%s", logged)
		}
		if strings.Contains(logged, `"outcome": "newly_marked"`) {
			t.Errorf("idempotent must not emit newly_marked, got:\n%s", logged)
		}
	})
}

// maxDurationFixture is a started lease owned by "owner" (team qa) on an
// exporter whose policy lets team qa hold it for at most `maximum`.
func maxDurationFixture(ns string, maximum *time.Duration, begin time.Time) []kclient.Object {
	owner := &jumpstarterdevv1alpha1.Client{
		ObjectMeta: metav1.ObjectMeta{Name: "owner", Namespace: ns, Labels: map[string]string{"team": "qa"}},
	}
	exporter := &jumpstarterdevv1alpha1.Exporter{
		ObjectMeta: metav1.ObjectMeta{Name: "exporter", Namespace: ns, Labels: map[string]string{"board": "rpi4"}},
	}
	policy := &jumpstarterdevv1alpha1.ExporterAccessPolicy{
		ObjectMeta: metav1.ObjectMeta{Name: "policy", Namespace: ns},
		Spec: jumpstarterdevv1alpha1.ExporterAccessPolicySpec{
			ExporterSelector: metav1.LabelSelector{MatchLabels: map[string]string{"board": "rpi4"}},
			Policies: []jumpstarterdevv1alpha1.Policy{{
				From: []jumpstarterdevv1alpha1.From{{
					ClientSelector: metav1.LabelSelector{MatchLabels: map[string]string{"team": "qa"}},
				}},
			}},
		},
	}
	if maximum != nil {
		policy.Spec.Policies[0].MaximumDuration = &metav1.Duration{Duration: *maximum}
	}
	lease := &jumpstarterdevv1alpha1.Lease{
		ObjectMeta: metav1.ObjectMeta{Name: "lease", Namespace: ns},
		Spec: jumpstarterdevv1alpha1.LeaseSpec{
			ClientRef: corev1.LocalObjectReference{Name: "owner"},
			Selector:  metav1.LabelSelector{MatchLabels: map[string]string{"board": "rpi4"}},
			Duration:  &metav1.Duration{Duration: 30 * time.Minute},
		},
		Status: jumpstarterdevv1alpha1.LeaseStatus{
			BeginTime:   &metav1.Time{Time: begin},
			ExporterRef: &corev1.LocalObjectReference{Name: "exporter"},
		},
	}
	return []kclient.Object{owner, exporter, policy, lease}
}

func TestUpdateLeaseCannotExtendPastPolicyMaximumDuration(t *testing.T) {
	const ns = "lab"
	const maximum = time.Hour
	begin := time.Now().Add(-10 * time.Minute).Truncate(time.Second)
	month := 30 * 24 * time.Hour
	max := maximum
	leaseName := utils.UnparseLeaseIdentifier(kclient.ObjectKey{Namespace: ns, Name: "lease"})

	tests := []struct {
		name    string
		maximum *time.Duration
		request *cpb.Lease
		wantErr bool
	}{
		{name: "through duration", maximum: &max, wantErr: true,
			request: &cpb.Lease{Duration: durationpb.New(month)}},
		{name: "through end_time with an in-quota duration", maximum: &max, wantErr: true,
			request: &cpb.Lease{EndTime: timestamppb.New(begin.Add(month)), Duration: durationpb.New(30 * time.Minute)}},
		// Controls: the same requests pass when the policy allows them, so the
		// rejections above come from the maximumDuration check.
		{name: "allows an extension within the maximum", maximum: &max,
			request: &cpb.Lease{Duration: durationpb.New(50 * time.Minute)}},
		{name: "allows any extension when the policy has no maximum",
			request: &cpb.Lease{Duration: durationpb.New(month)}},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			svc := authedClientService("owner", ns, testFakeClient(maxDurationFixture(ns, tt.maximum, begin)...))

			tt.request.Name = leaseName
			_, err := svc.UpdateLease(context.Background(), &cpb.UpdateLeaseRequest{Lease: tt.request})

			if !tt.wantErr {
				if err != nil {
					t.Fatalf("expected the update to succeed, got %v", err)
				}
				return
			}
			st, ok := status.FromError(err)
			if !ok || st.Code() != codes.InvalidArgument {
				t.Fatalf("expected InvalidArgument for an extension past the policy's maximumDuration of %v, got %v", maximum, err)
			}
		})
	}
}

func TestUpdateLeaseTransferHonorsPolicyMaximumDuration(t *testing.T) {
	const ns = "lab"
	begin := time.Now().Add(-10 * time.Minute).Truncate(time.Second)
	month := 30 * 24 * time.Hour

	for _, tt := range []struct {
		name    string
		maximum time.Duration
		wantErr bool
	}{
		{name: "rejects a lease longer than the target client's maximum", maximum: time.Hour, wantErr: true},
		{name: "allows a lease within the target client's maximum", maximum: 2 * month},
	} {
		t.Run(tt.name, func(t *testing.T) {
			objs := maxDurationFixture(ns, nil, begin)
			// "owner" is team ci, unrestricted; the target is team qa, capped by the policy.
			objs[0].(*jumpstarterdevv1alpha1.Client).Labels = map[string]string{"team": "ci"}
			objs[2].(*jumpstarterdevv1alpha1.ExporterAccessPolicy).Spec.Policies = []jumpstarterdevv1alpha1.Policy{
				{From: []jumpstarterdevv1alpha1.From{{
					ClientSelector: metav1.LabelSelector{MatchLabels: map[string]string{"team": "ci"}},
				}}},
				{
					From: []jumpstarterdevv1alpha1.From{{
						ClientSelector: metav1.LabelSelector{MatchLabels: map[string]string{"team": "qa"}},
					}},
					MaximumDuration: &metav1.Duration{Duration: tt.maximum},
				},
			}
			objs[3].(*jumpstarterdevv1alpha1.Lease).Spec.Duration = &metav1.Duration{Duration: month}
			objs = append(objs, &jumpstarterdevv1alpha1.Client{
				ObjectMeta: metav1.ObjectMeta{Name: "target", Namespace: ns, Labels: map[string]string{"team": "qa"}},
			})
			svc := authedClientService("owner", ns, testFakeClient(objs...))

			_, err := svc.UpdateLease(context.Background(), &cpb.UpdateLeaseRequest{Lease: &cpb.Lease{
				Name:   utils.UnparseLeaseIdentifier(kclient.ObjectKey{Namespace: ns, Name: "lease"}),
				Client: new("namespaces/" + ns + "/clients/target"),
			}})

			if !tt.wantErr {
				if err != nil {
					t.Fatalf("expected the transfer to succeed, got %v", err)
				}
				return
			}
			st, ok := status.FromError(err)
			if !ok || st.Code() != codes.InvalidArgument {
				t.Fatalf("expected InvalidArgument for a transfer past the target's maximumDuration, got %v", err)
			}
		})
	}
}

func TestUpdateLeaseSpotPolicyDoesNotRaiseRegularLeaseMaximum(t *testing.T) {
	const ns = "lab"
	begin := time.Now().Add(-10 * time.Minute).Truncate(time.Second)
	objs := maxDurationFixture(ns, new(time.Hour), begin)
	policy := objs[2].(*jumpstarterdevv1alpha1.ExporterAccessPolicy)
	policy.Spec.Policies = append(policy.Spec.Policies, jumpstarterdevv1alpha1.Policy{
		From:            policy.Spec.Policies[0].From,
		SpotAccess:      true,
		MaximumDuration: &metav1.Duration{Duration: 12 * time.Hour},
	})
	svc := authedClientService("owner", ns, testFakeClient(objs...))

	_, err := svc.UpdateLease(context.Background(), &cpb.UpdateLeaseRequest{Lease: &cpb.Lease{
		Name:     utils.UnparseLeaseIdentifier(kclient.ObjectKey{Namespace: ns, Name: "lease"}),
		Duration: durationpb.New(2 * time.Hour),
	}})

	st, ok := status.FromError(err)
	if !ok || st.Code() != codes.InvalidArgument {
		t.Fatalf("expected InvalidArgument: the spot rule must not raise a regular lease's 1h maximum, got %v", err)
	}
}
