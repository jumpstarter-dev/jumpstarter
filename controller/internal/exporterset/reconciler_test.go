/*
Copyright 2026 The Jumpstarter Authors

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package exporterset

import (
	"context"
	"errors"
	"slices"
	"strings"
	"testing"
	"time"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	virtualtargetv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/virtualtarget/v1alpha1"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/exporterset/provisioners/cuttlefish"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/exporterset/provisioners/qemu"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/record"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"
)

const testExporterSetUID = types.UID("es-uid-1234")

const (
	kindExporterSet = "ExporterSet"
	nsDefault       = "default"
	testEndpoint    = "grpc.test.example.com:8082"
)

func newScheme(t *testing.T) *runtime.Scheme {
	t.Helper()
	scheme := runtime.NewScheme()
	if err := virtualtargetv1alpha1.AddToScheme(scheme); err != nil {
		t.Fatalf("AddToScheme virtualtarget: %v", err)
	}
	if err := jumpstarterdevv1alpha1.AddToScheme(scheme); err != nil {
		t.Fatalf("AddToScheme jumpstarter: %v", err)
	}
	if err := corev1.AddToScheme(scheme); err != nil {
		t.Fatalf("AddToScheme corev1: %v", err)
	}
	return scheme
}

func makeExporterSet(opts ...func(*virtualtargetv1alpha1.ExporterSet)) *virtualtargetv1alpha1.ExporterSet {
	es := &virtualtargetv1alpha1.ExporterSet{
		ObjectMeta: metav1.ObjectMeta{
			Name:       "demo-set",
			Namespace:  nsDefault,
			UID:        testExporterSetUID,
			Generation: 1,
		},
		Spec: virtualtargetv1alpha1.ExporterSetSpec{
			MinReplicas:            2,
			MaxReplicas:            10,
			MinAvailableReplicas:   1,
			VirtualTargetClassName: "qemu-class",
			Selector: metav1.LabelSelector{
				MatchLabels: map[string]string{"exporterset": "demo-set"},
			},
			Template: virtualtargetv1alpha1.ExporterSetTemplate{
				Metadata: virtualtargetv1alpha1.EmbeddedObjectMeta{
					Labels: map[string]string{"exporterset": "demo-set"},
				},
			},
		},
	}
	for _, opt := range opts {
		opt(es)
	}
	return es
}

func makeVTC() *virtualtargetv1alpha1.VirtualTargetClass {
	return &virtualtargetv1alpha1.VirtualTargetClass{
		ObjectMeta: metav1.ObjectMeta{Name: "qemu-class", Namespace: nsDefault},
		Spec: virtualtargetv1alpha1.VirtualTargetClassSpec{
			Provisioner: qemu.ProvisionerName,
		},
	}
}

func makeExporter(name string, online bool, leased bool, enabled bool) *jumpstarterdevv1alpha1.Exporter {
	exp := &jumpstarterdevv1alpha1.Exporter{
		ObjectMeta: metav1.ObjectMeta{
			Name:      name,
			Namespace: nsDefault,
			Labels:    map[string]string{"exporterset": "demo-set"},
			OwnerReferences: []metav1.OwnerReference{{
				APIVersion: "virtualtarget.jumpstarter.dev/v1alpha1",
				Kind:       kindExporterSet,
				Name:       "demo-set",
				UID:        testExporterSetUID,
				Controller: new(true),
			}},
		},
		Spec: jumpstarterdevv1alpha1.ExporterSpec{
			Enabled: new(enabled),
		},
	}

	onlineStatus := metav1.ConditionFalse
	if online {
		onlineStatus = metav1.ConditionTrue
	}
	exp.Status.Conditions = []metav1.Condition{{
		Type:   string(jumpstarterdevv1alpha1.ExporterConditionTypeOnline),
		Status: onlineStatus,
	}}

	if leased {
		exp.Status.LeaseRef = &corev1.LocalObjectReference{Name: name + "-lease"}
	}

	return exp
}

func newReconciler(t *testing.T, objs ...client.Object) (*ExporterSetReconciler, client.Client) {
	t.Helper()
	scheme := newScheme(t)
	c := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(objs...).
		WithStatusSubresource(&virtualtargetv1alpha1.ExporterSet{}, &jumpstarterdevv1alpha1.Exporter{}).
		Build()
	r := &ExporterSetReconciler{
		Client:      c,
		Scheme:      scheme,
		Provisioner: qemu.New("dev"),
	}
	return r, c
}

func reconcileOnce(t *testing.T, r *ExporterSetReconciler) reconcile.Result {
	t.Helper()
	result, err := r.Reconcile(context.Background(), reconcile.Request{
		NamespacedName: types.NamespacedName{Name: "demo-set", Namespace: nsDefault},
	})
	if err != nil {
		t.Fatalf("Reconcile() error = %v", err)
	}
	return result
}

func getExporterSet(t *testing.T, c client.Client) virtualtargetv1alpha1.ExporterSet {
	t.Helper()
	var es virtualtargetv1alpha1.ExporterSet
	if err := c.Get(context.Background(),
		types.NamespacedName{Name: "demo-set", Namespace: nsDefault}, &es); err != nil {
		t.Fatalf("Get ExporterSet error = %v", err)
	}
	return es
}

func listExporters(t *testing.T, c client.Client) []jumpstarterdevv1alpha1.Exporter {
	t.Helper()
	var list jumpstarterdevv1alpha1.ExporterList
	if err := c.List(context.Background(), &list, client.InNamespace(nsDefault)); err != nil {
		t.Fatalf("List Exporters error = %v", err)
	}
	return list.Items
}

func listPods(t *testing.T, c client.Client) []corev1.Pod {
	t.Helper()
	var list corev1.PodList
	if err := c.List(context.Background(), &list, client.InNamespace(nsDefault)); err != nil {
		t.Fatalf("List Pods error = %v", err)
	}
	return list.Items
}

func assertInt32(t *testing.T, field string, got, want int32) {
	t.Helper()
	if got != want {
		t.Errorf("%s = %d, want %d", field, got, want)
	}
}

func makePod(name string, phase corev1.PodPhase) *corev1.Pod {
	return &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{
			Name:      name,
			Namespace: nsDefault,
			Labels: map[string]string{
				"exporterset": "demo-set",
				virtualtargetv1alpha1.LabelExporterSetName: "demo-set",
			},
			// Pods are owned by Exporters, not ExporterSets directly.
			OwnerReferences: []metav1.OwnerReference{{
				APIVersion: "jumpstarter.dev/v1alpha1",
				Kind:       kindExporter,
				Name:       name,
				UID:        types.UID(name + "-uid"),
				Controller: new(true),
			}},
		},
		Status: corev1.PodStatus{Phase: phase},
	}
}

func reconcileAndGet(t *testing.T, objs ...client.Object) virtualtargetv1alpha1.ExporterSet {
	t.Helper()
	scheme := newScheme(t)
	c := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(objs...).
		WithStatusSubresource(&virtualtargetv1alpha1.ExporterSet{}, &jumpstarterdevv1alpha1.Exporter{}).
		Build()
	r := &ExporterSetReconciler{
		Client:      c,
		Scheme:      scheme,
		Provisioner: qemu.New("dev"),
	}

	_, err := r.Reconcile(context.Background(), reconcile.Request{
		NamespacedName: types.NamespacedName{Name: "demo-set", Namespace: nsDefault},
	})
	if err != nil {
		t.Fatalf("Reconcile() error = %v", err)
	}

	var updated virtualtargetv1alpha1.ExporterSet
	if err := c.Get(context.Background(),
		types.NamespacedName{Name: "demo-set", Namespace: nsDefault}, &updated); err != nil {
		t.Fatalf("Get() error = %v", err)
	}
	return updated
}

// --- VTC resolution tests ---

func TestReconcile_virtualTargetClassNotFound(t *testing.T) {
	r, _ := newReconciler(t, makeExporterSet())
	result := reconcileOnce(t, r)
	if result.RequeueAfter != 0 {
		t.Fatalf("Reconcile() result = %#v, want no requeue", result)
	}
}

func TestReconcile_provisionerMismatch(t *testing.T) {
	vtc := &virtualtargetv1alpha1.VirtualTargetClass{
		ObjectMeta: metav1.ObjectMeta{Name: "other-class", Namespace: nsDefault},
		Spec: virtualtargetv1alpha1.VirtualTargetClassSpec{
			Provisioner: "other.jumpstarter.dev",
		},
	}
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.VirtualTargetClassName = "other-class"
	})
	r, c := newReconciler(t, vtc, es)
	result := reconcileOnce(t, r)
	if result.RequeueAfter != 0 {
		t.Fatalf("Reconcile() result = %#v, want no requeue", result)
	}
	updated := getExporterSet(t, c)
	if len(updated.Finalizers) != 0 {
		t.Errorf("provisioner mismatch added finalizers: %v", updated.Finalizers)
	}
}

func TestReconcileFinalizer_cleanupErrorKeepsFinalizer(t *testing.T) {
	cleanupErr := errors.New("remote API unavailable")
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		now := metav1.Now()
		es.DeletionTimestamp = &now
		es.Finalizers = []string{finalizerRemoteCleanupPrefix + qemu.ProvisionerName}
	})
	r, c := newReconciler(t, es, makeExporter("exporter-1", false, false, false))
	prov := &failingCleanupProvisioner{Provisioner: r.Provisioner, err: cleanupErr}
	r.Provisioner = prov

	done, err := r.reconcileFinalizer(context.Background(), es)
	if !errors.Is(err, cleanupErr) {
		t.Fatalf("reconcileFinalizer() error = %v, want %v", err, cleanupErr)
	}
	if done {
		t.Error("reconcileFinalizer() done = true after failed cleanup")
	}
	if prov.calls != 1 {
		t.Errorf("Cleanup() calls = %d, want 1", prov.calls)
	}

	updated := getExporterSet(t, c)
	if !containsString(updated.Finalizers, finalizerRemoteCleanupPrefix+qemu.ProvisionerName) {
		t.Errorf("cleanup finalizer was removed after failed cleanup: %v", updated.Finalizers)
	}
}

func TestReconcile_deletionWithoutVirtualTargetClassAttemptsCleanup(t *testing.T) {
	cleanupErr := errors.New("cleanup context unavailable")
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		now := metav1.Now()
		es.DeletionTimestamp = &now
		es.Finalizers = []string{finalizerRemoteCleanupPrefix + qemu.ProvisionerName}
	})
	r, c := newReconciler(t, es, makeExporter("exporter-1", false, false, false))
	prov := &failingCleanupProvisioner{Provisioner: r.Provisioner, err: cleanupErr}
	r.Provisioner = prov

	_, err := r.Reconcile(context.Background(), reconcile.Request{
		NamespacedName: types.NamespacedName{Name: es.Name, Namespace: es.Namespace},
	})
	if !errors.Is(err, cleanupErr) {
		t.Fatalf("Reconcile() error = %v, want %v", err, cleanupErr)
	}
	if prov.calls != 1 {
		t.Errorf("Cleanup() calls = %d, want 1", prov.calls)
	}
	updated := getExporterSet(t, c)
	if !containsString(updated.Finalizers, finalizerRemoteCleanupPrefix+qemu.ProvisionerName) {
		t.Errorf("cleanup finalizer was removed without cleanup context: %v", updated.Finalizers)
	}
}

type mockDeployerProvisioner struct {
	Provisioner
	deployed   bool
	deployedAt time.Time
}

func (p *mockDeployerProvisioner) Deploy(
	context.Context,
	*virtualtargetv1alpha1.ExporterSet,
	*virtualtargetv1alpha1.VirtualTargetClass,
	map[string]any,
	*virtualtargetv1alpha1.ImageOverrides,
	*jumpstarterdevv1alpha1.Exporter,
	string,
) error {
	return nil
}

func (p *mockDeployerProvisioner) DeployedAt(
	_ *jumpstarterdevv1alpha1.Exporter,
) (time.Time, bool) {
	return p.deployedAt, p.deployed
}

type failingCleanupProvisioner struct {
	Provisioner
	err   error
	calls int
}

func (p *failingCleanupProvisioner) Cleanup(
	context.Context,
	*virtualtargetv1alpha1.ExporterSet,
	*jumpstarterdevv1alpha1.Exporter,
) error {
	p.calls++
	return p.err
}

type renderBeforeEnrichProvisioner struct {
	Provisioner
	rendered bool
}

func (p *renderBeforeEnrichProvisioner) RenderPod(
	ctx context.Context,
	exporterSet *virtualtargetv1alpha1.ExporterSet,
	vtc *virtualtargetv1alpha1.VirtualTargetClass,
	mergedParameters map[string]any,
	images *virtualtargetv1alpha1.ImageOverrides,
	exporter *jumpstarterdevv1alpha1.Exporter,
) (*corev1.Pod, error) {
	p.rendered = true
	return p.Provisioner.RenderPod(ctx, exporterSet, vtc, mergedParameters, images, exporter)
}

func (p *renderBeforeEnrichProvisioner) EnrichExporterExport(
	ctx context.Context,
	vtc *virtualtargetv1alpha1.VirtualTargetClass,
	drivers []virtualtargetv1alpha1.DriverConfig,
	mergedParameters map[string]any,
	exporter *jumpstarterdevv1alpha1.Exporter,
) ([]virtualtargetv1alpha1.DriverConfig, error) {
	if !p.rendered {
		return nil, errors.New("EnrichExporterExport called before RenderPod")
	}
	return p.Provisioner.EnrichExporterExport(ctx, vtc, drivers, mergedParameters, exporter)
}

func containsString(values []string, want string) bool {
	return slices.Contains(values, want)
}

// --- Scale-up tests ---

func TestReconcile_scaleUp_noExporters_createsMinReplicas(t *testing.T) {
	caCM := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{
			Name:      caConfigMapName,
			Namespace: nsDefault,
		},
		Data: map[string]string{
			caConfigMapKey: "-----BEGIN CERTIFICATE-----\ntest\n-----END CERTIFICATE-----\n",
		},
	}
	r, c := newReconciler(t, makeExporterSet(), makeVTC(), caCM)

	// Phase 1: minReplicas=2, one Exporter per reconcile.
	for range 2 {
		reconcileOnce(t, r)
	}

	exporters := listExporters(t, c)
	if len(exporters) != 2 {
		t.Fatalf("expected 2 Exporters (minReplicas), got %d", len(exporters))
	}

	// No Pods yet — credentials not ready.
	pods := listPods(t, c)
	if len(pods) != 0 {
		t.Fatalf("expected 0 Pods before credentials, got %d", len(pods))
	}

	for _, exp := range exporters {
		if !isOwnedBy(&exp, testExporterSetUID) {
			t.Errorf("Exporter %s not owned by ExporterSet", exp.Name)
		}
		if !exp.IsEnabled() {
			t.Errorf("Exporter %s should be enabled", exp.Name)
		}
	}

	// Phase 2: simulate credentials and endpoint on each Exporter.
	for i := range exporters {
		exp := &exporters[i]
		credSecret := &corev1.Secret{
			ObjectMeta: metav1.ObjectMeta{
				Name:      "cred-" + exp.Name,
				Namespace: nsDefault,
			},
			Data: map[string][]byte{
				"token": []byte("test-token-" + exp.Name),
			},
		}
		if err := c.Create(context.Background(), credSecret); err != nil {
			t.Fatalf("create credential Secret: %v", err)
		}
		exp.Status.Credential = &corev1.LocalObjectReference{Name: credSecret.Name}
		exp.Status.Endpoint = testEndpoint
		if err := c.Status().Update(context.Background(), exp); err != nil {
			t.Fatalf("update Exporter status: %v", err)
		}
	}

	reconcileOnce(t, r)

	pods = listPods(t, c)
	if len(pods) != 2 {
		t.Fatalf("expected 2 Pods after credentials, got %d", len(pods))
	}

	for _, pod := range pods {
		ownedByExporter := false
		for _, ref := range pod.OwnerReferences {
			if ref.Kind == kindExporter && ref.Controller != nil && *ref.Controller {
				ownedByExporter = true
				break
			}
		}
		if !ownedByExporter {
			t.Errorf("Pod %s should be owned by an Exporter", pod.Name)
		}

		ownedByES := false
		for _, ref := range pod.OwnerReferences {
			if ref.UID == testExporterSetUID {
				ownedByES = true
			}
		}
		if ownedByES {
			t.Errorf("Pod %s should NOT be directly owned by ExporterSet", pod.Name)
		}

		if pod.Labels[virtualtargetv1alpha1.LabelExporterSetName] != "demo-set" {
			t.Errorf("Pod %s missing ExporterSet label", pod.Name)
		}
	}
}

func TestReconcile_scaleUp_warmBuffer(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 0
		es.Spec.MinAvailableReplicas = 3
	})
	r, c := newReconciler(t, es, makeVTC())

	// minAvailableReplicas=3: one Exporter per reconcile.
	for range 3 {
		reconcileOnce(t, r)
	}

	exporters := listExporters(t, c)
	if len(exporters) != 3 {
		t.Fatalf("expected 3 Exporters (minAvailableReplicas), got %d", len(exporters))
	}
}

func TestReconcile_scaleUp_respectsMaxReplicas(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 0
		es.Spec.MinAvailableReplicas = 5
		es.Spec.MaxReplicas = 3
	})
	r, c := newReconciler(t, es, makeVTC())

	// maxReplicas=3: 3 reconciles create 3, the 4th is a no-op (capped).
	for range 4 {
		reconcileOnce(t, r)
	}

	exporters := listExporters(t, c)
	if len(exporters) != 3 {
		t.Fatalf("expected 3 Exporters (capped by maxReplicas), got %d", len(exporters))
	}
}

func TestReconcile_scaleUp_refillsWarmBuffer(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 0
		es.Spec.MinAvailableReplicas = 2
	})

	r, c := newReconciler(t,
		es, makeVTC(),
		makeExporter("exp-1", true, true, true),  // online, leased
		makeExporter("exp-2", true, false, true), // online, not leased (available=1)
	)

	reconcileOnce(t, r)

	exporters := listExporters(t, c)
	if len(exporters) != 3 {
		t.Fatalf("expected 3 Exporters (refilled warm buffer), got %d", len(exporters))
	}
}

func TestReconcile_scaleUp_noOpWhenSufficient(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 2
		es.Spec.MinAvailableReplicas = 1
	})

	r, c := newReconciler(t,
		es, makeVTC(),
		makeExporter("exp-1", true, false, true),
		makeExporter("exp-2", true, false, true),
	)

	reconcileOnce(t, r)

	exporters := listExporters(t, c)
	if len(exporters) != 2 {
		t.Fatalf("expected 2 Exporters (no change), got %d", len(exporters))
	}
}

func TestReconcile_scaleUp_atMaxReplicas_noOp(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 0
		es.Spec.MinAvailableReplicas = 5
		es.Spec.MaxReplicas = 2
	})

	r, c := newReconciler(t,
		es, makeVTC(),
		makeExporter("exp-1", true, true, true),
		makeExporter("exp-2", true, true, true),
	)

	reconcileOnce(t, r)

	exporters := listExporters(t, c)
	if len(exporters) != 2 {
		t.Fatalf("expected 2 Exporters (at maxReplicas), got %d", len(exporters))
	}
}

// --- Scale-down tests ---

func TestReconcile_scaleDown_setsAnnotationAndRequeues(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 1
		es.Spec.MinAvailableReplicas = 1
	})

	r, c := newReconciler(t,
		es, makeVTC(),
		makeExporter("exp-1", true, false, true),
		makeExporter("exp-2", true, false, true),
		makeExporter("exp-3", true, false, true),
	)

	result := reconcileOnce(t, r)

	if result.RequeueAfter == 0 {
		t.Fatal("expected RequeueAfter for cooldown, got 0")
	}

	updated := getExporterSet(t, c)
	if _, ok := updated.Annotations[annotationSurplusSince]; !ok {
		t.Fatal("expected surplus-since annotation to be set")
	}

	exporters := listExporters(t, c)
	if len(exporters) != 3 {
		t.Fatalf("expected 3 Exporters (cooldown not elapsed), got %d", len(exporters))
	}
}

func TestReconcile_scaleDown_afterCooldown_disablesExporter(t *testing.T) {
	cooldown := 1 * time.Second
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 1
		es.Spec.MinAvailableReplicas = 1
		es.Spec.ScaleDownCooldown = &metav1.Duration{Duration: cooldown}
		es.Annotations = map[string]string{
			annotationSurplusSince: time.Now().Add(-2 * cooldown).UTC().Format(time.RFC3339),
		}
	})

	r, c := newReconciler(t,
		es, makeVTC(),
		makeExporter("exp-1", true, false, true),
		makeExporter("exp-2", true, false, true),
		makeExporter("exp-3", true, false, true),
	)

	result := reconcileOnce(t, r)

	// After disabling an exporter the controller resets the annotation and
	// returns RequeueAfter: cooldown (not an immediate Requeue).
	if result.RequeueAfter == 0 {
		t.Fatal("expected RequeueAfter > 0 after disabling exporter")
	}

	exporters := listExporters(t, c)
	disabledCount := 0
	for _, exp := range exporters {
		if !exp.IsEnabled() {
			disabledCount++
		}
	}
	if disabledCount != 1 {
		t.Fatalf("expected 1 disabled Exporter, got %d", disabledCount)
	}
}

func TestReconcile_scaleDown_deletesDisabledUnleasedExporter(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 1
		es.Spec.MinAvailableReplicas = 1
	})

	r, c := newReconciler(t,
		es, makeVTC(),
		makeExporter("exp-1", true, false, true),
		makeExporter("exp-2", true, false, true),
		makeExporter("exp-disabled", true, false, false), // disabled, unleased -> cleaned up
	)

	reconcileOnce(t, r)

	exporters := listExporters(t, c)
	if len(exporters) != 2 {
		t.Fatalf("expected 2 Exporters after cleanup, got %d", len(exporters))
	}

	for _, exp := range exporters {
		if exp.Name == "exp-disabled" {
			t.Fatal("disabled exporter should have been cleaned up")
		}
	}
}

func TestReconcile_scaleDown_doesNotDeleteLeasedDisabledExporter(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 1
		es.Spec.MinAvailableReplicas = 1
	})

	r, c := newReconciler(t,
		es, makeVTC(),
		makeExporter("exp-1", true, false, true),
		makeExporter("exp-2", true, false, true),
		makeExporter("exp-disabled-leased", true, true, false), // disabled but still leased
	)

	reconcileOnce(t, r)

	exporters := listExporters(t, c)
	if len(exporters) != 3 {
		t.Fatalf("expected 3 Exporters (leased disabled not deleted), got %d", len(exporters))
	}
}

func TestReconcile_exitAndReplace_deletesSucceededUnleasedExporter(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 0
		es.Spec.MaxReplicas = 1
		es.Spec.MinAvailableReplicas = 1
		es.Spec.RecycleStrategy = virtualtargetv1alpha1.RecycleStrategyExitAndReplace
	})

	// Offline exporter with Succeeded Pod (exitOnLeaseEnd completed).
	r, c := newReconciler(t,
		es, makeVTC(),
		makeExporter("exp-dead", false, false, true),
		makePod("exp-dead", corev1.PodSucceeded),
	)

	reconcileOnce(t, r)

	exporters := listExporters(t, c)
	if len(exporters) != 0 {
		t.Fatalf("expected Succeeded exporter deleted for ExitAndReplace, got %d", len(exporters))
	}
}

func TestReconcile_exitAndReplace_deletesFailedUnleasedExporter(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 0
		es.Spec.MaxReplicas = 1
		es.Spec.MinAvailableReplicas = 1
	})

	r, c := newReconciler(t,
		es, makeVTC(),
		makeExporter("exp-crash", false, false, true),
		makePod("exp-crash", corev1.PodFailed),
	)

	reconcileOnce(t, r)

	exporters := listExporters(t, c)
	if len(exporters) != 0 {
		t.Fatalf("expected Failed exporter deleted, got %d", len(exporters))
	}
}

func TestReconcile_exitAndReplace_retriesCleanupBeforeRetiringExporter(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 1
		es.Spec.MaxReplicas = 1
	})
	r, c := newReconciler(t,
		es, makeVTC(),
		makeExporter("exp-dead", false, false, true),
		makePod("exp-dead", corev1.PodSucceeded),
	)
	cleanupErr := errors.New("remote cleanup unavailable")
	prov := &failingCleanupProvisioner{Provisioner: r.Provisioner, err: cleanupErr}
	r.Provisioner = prov
	_, err := r.Reconcile(context.Background(), reconcile.Request{
		NamespacedName: types.NamespacedName{Name: es.Name, Namespace: es.Namespace},
	})
	if !errors.Is(err, cleanupErr) {
		t.Fatalf("cleanup failure must be retried: %v", err)
	}
	exporters := listExporters(t, c)
	if len(exporters) != 1 || exporters[0].Name != "exp-dead" {
		t.Fatal("cleanup failure must preserve the old Exporter for retry")
	}
	prov.err = nil
	reconcileOnce(t, r)
	if prov.calls != 2 || len(listExporters(t, c)) != 0 {
		t.Fatal("successful cleanup must retire the old Exporter")
	}
	reconcileOnce(t, r)
	exporters = listExporters(t, c)
	if len(exporters) != 1 || exporters[0].Name == "exp-dead" {
		t.Fatal("the pool must refill with a new Exporter after cleanup succeeds")
	}
}

func TestReconcile_exitAndReplace_keepsRunningExporter(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 0
		es.Spec.MaxReplicas = 1
		es.Spec.MinAvailableReplicas = 1
	})

	r, c := newReconciler(t,
		es, makeVTC(),
		makeExporter("exp-live", true, false, true),
		makePod("exp-live", corev1.PodRunning),
	)

	reconcileOnce(t, r)

	exporters := listExporters(t, c)
	if len(exporters) != 1 {
		t.Fatalf("expected Running exporter kept, got %d", len(exporters))
	}
}

func TestReconcile_exitAndReplace_keepsLeasedTerminalExporter(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 0
		es.Spec.MaxReplicas = 1
		es.Spec.MinAvailableReplicas = 1
	})

	r, c := newReconciler(t,
		es, makeVTC(),
		makeExporter("exp-leased-dead", false, true, true),
		makePod("exp-leased-dead", corev1.PodSucceeded),
	)

	reconcileOnce(t, r)

	exporters := listExporters(t, c)
	if len(exporters) != 1 {
		t.Fatalf("expected leased terminal exporter kept until lease clears, got %d", len(exporters))
	}
}

func TestReconcile_inPlaceReuse_keepsFailedUnleasedExporter(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 0
		es.Spec.MaxReplicas = 1
		es.Spec.MinAvailableReplicas = 1
		es.Spec.RecycleStrategy = virtualtargetv1alpha1.RecycleStrategyInPlaceReuse
	})

	r, c := newReconciler(t,
		es, makeVTC(),
		makeExporter("exp-oom", false, false, true),
		makePod("exp-oom", corev1.PodFailed),
	)

	reconcileOnce(t, r)

	exporters := listExporters(t, c)
	if len(exporters) != 1 {
		t.Fatalf("expected InPlaceReuse Failed exporter kept, got %d", len(exporters))
	}
}

func TestReconcile_exitAndReplace_keepsExporterWithNoPods(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 0
		es.Spec.MaxReplicas = 1
		es.Spec.MinAvailableReplicas = 1
		es.Spec.RecycleStrategy = virtualtargetv1alpha1.RecycleStrategyExitAndReplace
	})

	// Fresh exporter awaiting Pod creation must not be deleted: allPodsTerminal
	// returns false for an empty pod slice.
	r, c := newReconciler(t,
		es, makeVTC(),
		makeExporter("exp-new", false, false, true),
	)

	reconcileOnce(t, r)

	exporters := listExporters(t, c)
	if len(exporters) != 1 {
		t.Fatalf("expected exporter with no pods kept, got %d", len(exporters))
	}
}

func TestAllPodsTerminal_emptyReturnsFalse(t *testing.T) {
	if allPodsTerminal(nil) {
		t.Fatal("allPodsTerminal(nil) = true, want false")
	}
	if allPodsTerminal([]corev1.Pod{}) {
		t.Fatal("allPodsTerminal([]) = true, want false")
	}
}

func TestReconcile_exitAndReplace_maxReplicasRefillsAfterDelete(t *testing.T) {
	caCM := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{
			Name:      caConfigMapName,
			Namespace: nsDefault,
		},
		Data: map[string]string{
			caConfigMapKey: "-----BEGIN CERTIFICATE-----\ntest\n-----END CERTIFICATE-----\n",
		},
	}
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 0
		es.Spec.MaxReplicas = 1
		es.Spec.MinAvailableReplicas = 1
	})

	r, c := newReconciler(t,
		es, makeVTC(), caCM,
		makeExporter("exp-dead", false, false, true),
		makePod("exp-dead", corev1.PodSucceeded),
	)

	// First reconcile: delete terminal exporter (frees the maxReplicas slot).
	reconcileOnce(t, r)
	if got := len(listExporters(t, c)); got != 0 {
		t.Fatalf("after cleanup: expected 0 exporters, got %d", got)
	}

	// Second reconcile: warm buffer scale-up creates a replacement.
	reconcileOnce(t, r)
	exporters := listExporters(t, c)
	if len(exporters) != 1 {
		t.Fatalf("after refill: expected 1 exporter, got %d", len(exporters))
	}
	if exporters[0].Name == "exp-dead" {
		t.Fatal("replacement should be a new Exporter, not exp-dead")
	}
}

func TestReconcile_scaleDown_respectsMinReplicas(t *testing.T) {
	cooldown := 1 * time.Second
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 3
		es.Spec.MinAvailableReplicas = 0
		es.Spec.ScaleDownCooldown = &metav1.Duration{Duration: cooldown}
		es.Annotations = map[string]string{
			annotationSurplusSince: time.Now().Add(-2 * cooldown).UTC().Format(time.RFC3339),
		}
	})

	r, c := newReconciler(t,
		es, makeVTC(),
		makeExporter("exp-1", true, false, true),
		makeExporter("exp-2", true, false, true),
		makeExporter("exp-3", true, false, true),
	)

	reconcileOnce(t, r)

	exporters := listExporters(t, c)
	if len(exporters) != 3 {
		t.Fatalf("expected 3 Exporters (at minReplicas), got %d", len(exporters))
	}
}

// --- Ownership chain tests ---

func TestReconcile_ownershipChain_exporterOwnedByExporterSet(t *testing.T) {
	r, c := newReconciler(t, makeExporterSet(), makeVTC())

	reconcileOnce(t, r)

	exporters := listExporters(t, c)
	for _, exp := range exporters {
		found := false
		for _, ref := range exp.OwnerReferences {
			if ref.UID == testExporterSetUID &&
				ref.Kind == kindExporterSet &&
				ref.Controller != nil && *ref.Controller {
				found = true
			}
		}
		if !found {
			t.Errorf("Exporter %s should be controller-owned by ExporterSet", exp.Name)
		}
	}
}

func TestReconcile_ownershipChain_podOwnedByExporter(t *testing.T) {
	caCM := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{
			Name:      caConfigMapName,
			Namespace: nsDefault,
		},
		Data: map[string]string{
			caConfigMapKey: "-----BEGIN CERTIFICATE-----\ntest\n-----END CERTIFICATE-----\n",
		},
	}
	r, c := newReconciler(t, makeExporterSet(), makeVTC(), caCM)

	// Phase 1: create Exporters.
	reconcileOnce(t, r)

	exporters := listExporters(t, c)
	if len(exporters) == 0 {
		t.Fatal("expected at least 1 Exporter")
	}

	// Phase 2: simulate credentials.
	for i := range exporters {
		exp := &exporters[i]
		credSecret := &corev1.Secret{
			ObjectMeta: metav1.ObjectMeta{
				Name:      "cred-" + exp.Name,
				Namespace: nsDefault,
			},
			Data: map[string][]byte{
				"token": []byte("test-token-" + exp.Name),
			},
		}
		if err := c.Create(context.Background(), credSecret); err != nil {
			t.Fatalf("create credential Secret: %v", err)
		}
		exp.Status.Credential = &corev1.LocalObjectReference{Name: credSecret.Name}
		exp.Status.Endpoint = testEndpoint
		if err := c.Status().Update(context.Background(), exp); err != nil {
			t.Fatalf("update Exporter status: %v", err)
		}
	}

	reconcileOnce(t, r)

	// Re-read exporters after reconcile.
	exporters = listExporters(t, c)
	pods := listPods(t, c)

	if len(pods) == 0 {
		t.Fatal("expected at least 1 Pod after credentials are ready")
	}

	exporterUIDs := make(map[types.UID]bool)
	for _, exp := range exporters {
		exporterUIDs[exp.UID] = true
	}

	for _, pod := range pods {
		ownedByExporter := false
		for _, ref := range pod.OwnerReferences {
			if ref.Kind == kindExporter &&
				ref.Controller != nil && *ref.Controller &&
				exporterUIDs[ref.UID] {
				ownedByExporter = true
			}
		}
		if !ownedByExporter {
			t.Errorf("Pod %s should be controller-owned by an Exporter", pod.Name)
		}

		ownedByES := false
		for _, ref := range pod.OwnerReferences {
			if ref.UID == testExporterSetUID {
				ownedByES = true
			}
		}
		if ownedByES {
			t.Errorf("Pod %s should NOT be directly owned by ExporterSet", pod.Name)
		}
	}
}

// --- Pod watch mapping tests ---

func TestFindExporterSetForPod_returnsRequestForLabeledPod(t *testing.T) {
	r, _ := newReconciler(t)
	pod := &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-pod",
			Namespace: nsDefault,
			Labels:    map[string]string{virtualtargetv1alpha1.LabelExporterSetName: "my-set"},
		},
	}

	requests := r.findExporterSetForPod(context.Background(), pod)
	if len(requests) != 1 {
		t.Fatalf("got %d requests, want 1", len(requests))
	}
	if requests[0].Name != "my-set" || requests[0].Namespace != nsDefault {
		t.Errorf("request = %#v, want my-set/default", requests[0])
	}
}

func TestFindExporterSetForPod_returnsNilForUnlabeledPod(t *testing.T) {
	r, _ := newReconciler(t)
	pod := &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "unrelated-pod",
			Namespace: nsDefault,
		},
	}

	requests := r.findExporterSetForPod(context.Background(), pod)
	if len(requests) != 0 {
		t.Errorf("got %d requests, want 0", len(requests))
	}
}

func TestFindExporterSetForPod_returnsNilForNonPod(t *testing.T) {
	r, _ := newReconciler(t)
	requests := r.findExporterSetForPod(context.Background(), &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{Name: "cm", Namespace: nsDefault},
	})
	if requests != nil {
		t.Errorf("got %#v, want nil", requests)
	}
}

// --- VTC watch mapping tests ---

func TestFindExporterSetsForVTC_filtersByClassName(t *testing.T) {
	vtc := makeVTC()
	matching := &virtualtargetv1alpha1.ExporterSet{
		ObjectMeta: metav1.ObjectMeta{Name: "matching", Namespace: nsDefault},
		Spec: virtualtargetv1alpha1.ExporterSetSpec{
			VirtualTargetClassName: "qemu-class",
		},
	}
	other := &virtualtargetv1alpha1.ExporterSet{
		ObjectMeta: metav1.ObjectMeta{Name: "other", Namespace: nsDefault},
		Spec: virtualtargetv1alpha1.ExporterSetSpec{
			VirtualTargetClassName: "other-class",
		},
	}
	r, _ := newReconciler(t, vtc, matching, other)

	requests := r.findExporterSetsForVTC(context.Background(), vtc)
	if len(requests) != 1 {
		t.Fatalf("got %d requests, want 1: %#v", len(requests), requests)
	}
	if requests[0].Name != "matching" || requests[0].Namespace != nsDefault {
		t.Errorf("request = %#v, want matching/default", requests[0])
	}
}

func TestFindExporterSetsForVTC_ignoresNonVTC(t *testing.T) {
	r, _ := newReconciler(t)
	requests := r.findExporterSetsForVTC(context.Background(), &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{Name: "pod", Namespace: nsDefault},
	})
	if requests != nil {
		t.Errorf("got %#v, want nil", requests)
	}
}

// --- computePoolState tests ---

func TestComputePoolState(t *testing.T) {
	exporters := []jumpstarterdevv1alpha1.Exporter{
		*makeExporter("e1", true, false, true),  // online, unleased, enabled -> available, ready
		*makeExporter("e2", true, true, true),   // online, leased, enabled -> ready, leased
		*makeExporter("e3", false, false, true), // offline, unleased, enabled
		*makeExporter("e4", true, false, false), // online, unleased, disabled -> ready (not available)
	}

	state := computePoolState(exporters)
	assertInt32(t, "replicas", state.replicas, 4)
	assertInt32(t, "ready", state.ready, 3)
	assertInt32(t, "available", state.available, 1)
	assertInt32(t, "leased", state.leased, 1)
}

// --- Deep merge tests ---

func TestDeepMerge_mapsRecursive(t *testing.T) {
	base := map[string]any{
		"resources": map[string]any{
			"cpu":    "4",
			"memory": "4Gi",
		},
		"storage": map[string]any{
			"size": "16Gi",
		},
		"firmware": map[string]any{
			"url": "registry.example.com/fw:v1",
		},
	}
	override := map[string]any{
		"resources": map[string]any{
			"memory": "8Gi",
		},
	}

	result := DeepMerge(base, override)

	resources := result["resources"].(map[string]any)
	if resources["cpu"] != "4" {
		t.Errorf("cpu = %v, want 4", resources["cpu"])
	}
	if resources["memory"] != "8Gi" {
		t.Errorf("memory = %v, want 8Gi", resources["memory"])
	}

	storage := result["storage"].(map[string]any)
	if storage["size"] != "16Gi" {
		t.Errorf("storage.size = %v, want 16Gi", storage["size"])
	}

	firmware := result["firmware"].(map[string]any)
	if firmware["url"] != "registry.example.com/fw:v1" {
		t.Errorf("firmware.url = %v, want original", firmware["url"])
	}
}

func TestDeepMerge_scalarReplace(t *testing.T) {
	base := map[string]any{"machineType": "virt"}
	override := map[string]any{"machineType": "q35"}

	result := DeepMerge(base, override)
	if result["machineType"] != "q35" {
		t.Errorf("machineType = %v, want q35", result["machineType"])
	}
}

func TestDeepMerge_listReplace(t *testing.T) {
	base := map[string]any{"ports": []any{22, 80}}
	override := map[string]any{"ports": []any{443}}

	result := DeepMerge(base, override)
	ports := result["ports"].([]any)
	if len(ports) != 1 || ports[0] != 443 {
		t.Errorf("ports = %v, want [443]", ports)
	}
}

// --- Status update tests ---

func TestReconcile_statusUpdated(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 0
		es.Spec.MinAvailableReplicas = 0
	})

	r, c := newReconciler(t,
		es, makeVTC(),
		makeExporter("exp-1", true, false, true),
		makeExporter("exp-2", true, true, true),
		makeExporter("exp-3", false, false, true),
	)

	reconcileOnce(t, r)

	updated := getExporterSet(t, c)
	assertInt32(t, "Replicas", updated.Status.Replicas, 3)
	assertInt32(t, "ReadyReplicas", updated.Status.ReadyReplicas, 2)
	assertInt32(t, "AvailableReplicas", updated.Status.AvailableReplicas, 1)
	assertInt32(t, "LeasedReplicas", updated.Status.LeasedReplicas, 1)
}

// --- Idempotency test ---

func TestReconcile_idempotent(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 2
		es.Spec.MinAvailableReplicas = 1
	})

	r, c := newReconciler(t,
		es, makeVTC(),
		makeExporter("exp-1", true, false, true),
		makeExporter("exp-2", true, true, true),
	)

	reconcileOnce(t, r)
	reconcileOnce(t, r)

	exporters := listExporters(t, c)
	if len(exporters) != 2 {
		t.Fatalf("expected 2 Exporters after idempotent reconcile, got %d", len(exporters))
	}
}

// --- In-memory race guard test ---

func TestReconcile_scaleDown_inMemoryGuardPreventsRapidDisables(t *testing.T) {
	// Long cooldown so only the in-memory guard (not the annotation check)
	// can block the third reconcile.
	cooldown := 10 * time.Second
	pastTimestamp := time.Now().Add(-2 * cooldown).UTC().Format(time.RFC3339)

	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 0
		es.Spec.MinAvailableReplicas = 0
		es.Spec.ScaleDownCooldown = &metav1.Duration{Duration: cooldown}
		es.Annotations = map[string]string{
			annotationSurplusSince: pastTimestamp,
		}
	})

	r, c := newReconciler(t,
		es, makeVTC(),
		makeExporter("exp-1", true, false, true),
		makeExporter("exp-2", true, false, true),
	)

	// Reconcile 1: cooldown elapsed → disables exp-1, records lastScaleDownAction.
	reconcileOnce(t, r)

	// Reconcile 2: cleanupDisabledExporters deletes exp-1, returns early.
	// The stale annotation doesn't matter here because cleanup short-circuits.
	reconcileOnce(t, r)

	// Simulate cache lag before reconcile 3: reset the annotation back to the
	// stale past timestamp, as if the informer hasn't seen setSurplusAnnotation.
	var fresh virtualtargetv1alpha1.ExporterSet
	if err := c.Get(context.Background(),
		types.NamespacedName{Name: "demo-set", Namespace: nsDefault}, &fresh); err != nil {
		t.Fatalf("Get ExporterSet: %v", err)
	}
	if fresh.Annotations == nil {
		fresh.Annotations = make(map[string]string)
	}
	fresh.Annotations[annotationSurplusSince] = pastTimestamp
	if err := c.Update(context.Background(), &fresh); err != nil {
		t.Fatalf("Reset annotation: %v", err)
	}

	// Reconcile 3: only exp-2 remains. Annotation appears elapsed again, but
	// the in-memory guard (lastScaleDownAction < cooldown ago) must block it.
	reconcileOnce(t, r)

	exporters := listExporters(t, c)
	if len(exporters) != 1 {
		t.Fatalf("expected 1 exporter remaining, got %d", len(exporters))
	}
	if !exporters[0].IsEnabled() {
		t.Fatal("in-memory guard should have blocked disabling the remaining exporter")
	}
}

func TestReconcile_ignoresUnownedExporters(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 0
		es.Spec.MinAvailableReplicas = 0
	})

	unowned := makeExporter("unowned", true, false, true)
	unowned.OwnerReferences = nil

	r, c := newReconciler(t, es, makeVTC(), unowned)

	reconcileOnce(t, r)

	updated := getExporterSet(t, c)
	assertInt32(t, "Replicas", updated.Status.Replicas, 0)
}

// --- Demand-driven scale-up tests ---

func makePendingLease(name string, selectorLabels map[string]string) *jumpstarterdevv1alpha1.Lease {
	return &jumpstarterdevv1alpha1.Lease{
		ObjectMeta: metav1.ObjectMeta{
			Name:      name,
			Namespace: nsDefault,
		},
		Spec: jumpstarterdevv1alpha1.LeaseSpec{
			ClientRef: corev1.LocalObjectReference{Name: "test-client"},
			Selector: metav1.LabelSelector{
				MatchLabels: selectorLabels,
			},
		},
		Status: jumpstarterdevv1alpha1.LeaseStatus{
			Ended: false,
			Conditions: []metav1.Condition{{
				Type:   string(jumpstarterdevv1alpha1.LeaseConditionTypePending),
				Status: metav1.ConditionTrue,
			}},
		},
	}
}

func TestReconcile_demandDriven_scalesUpForPendingLease(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 0
		es.Spec.MinAvailableReplicas = 0
		es.Spec.MaxReplicas = 5
	})

	// One pending lease matching the ExporterSet's template labels.
	lease := makePendingLease("pending-1", map[string]string{"exporterset": "demo-set"})

	r, c := newReconciler(t, es, makeVTC(), lease)

	reconcileOnce(t, r)

	exporters := listExporters(t, c)
	if len(exporters) != 1 {
		t.Fatalf("expected 1 Exporter (demand-driven scale-up), got %d", len(exporters))
	}
}

// The lease controller makes such a lease wait for this set, so the set must
// count it: identity labels are on every member, not in the template.
func TestReconcile_demandDriven_countsLeaseSelectingTheSetByName(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 0
		es.Spec.MinAvailableReplicas = 0
		es.Spec.MaxReplicas = 5
	})
	lease := makePendingLease("by-name", map[string]string{virtualtargetv1alpha1.LabelExporterSetName: "demo-set"})

	r, c := newReconciler(t, es, makeVTC(), lease)

	reconcileOnce(t, r)

	if exporters := listExporters(t, c); len(exporters) != 1 {
		t.Fatalf("expected 1 Exporter for a lease selecting the set by name, got %d", len(exporters))
	}
	if requests := r.findExporterSetsForLease(context.Background(), lease); len(requests) != 1 {
		t.Fatalf("got %d requests for a lease selecting the set by name, want 1", len(requests))
	}
}

func TestReconcile_demandDriven_noScaleUpWhenAvailableExists(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 0
		es.Spec.MinAvailableReplicas = 0
		es.Spec.MaxReplicas = 5
	})

	// A pending lease, but there's already an available exporter.
	lease := makePendingLease("pending-1", map[string]string{"exporterset": "demo-set"})
	exp := makeExporter("exp-1", true, false, true) // online, unleased = available

	r, c := newReconciler(t, es, makeVTC(), lease, exp)

	reconcileOnce(t, r)

	exporters := listExporters(t, c)
	if len(exporters) != 1 {
		t.Fatalf("expected 1 Exporter (no scale-up, available exists), got %d", len(exporters))
	}
}

func TestReconcile_demandDriven_respectsMaxReplicas(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 0
		es.Spec.MinAvailableReplicas = 0
		es.Spec.MaxReplicas = 2
	})

	// Three pending leases but maxReplicas=2 caps us.
	lease1 := makePendingLease("pending-1", map[string]string{"exporterset": "demo-set"})
	lease2 := makePendingLease("pending-2", map[string]string{"exporterset": "demo-set"})
	lease3 := makePendingLease("pending-3", map[string]string{"exporterset": "demo-set"})

	r, c := newReconciler(t, es, makeVTC(), lease1, lease2, lease3)

	// 3 reconciles: first 2 create, 3rd is capped.
	for range 3 {
		reconcileOnce(t, r)
	}

	exporters := listExporters(t, c)
	if len(exporters) != 2 {
		t.Fatalf("expected 2 Exporters (capped by maxReplicas), got %d", len(exporters))
	}
}

func TestReconcile_demandDriven_ignoresNonMatchingLeases(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 0
		es.Spec.MinAvailableReplicas = 0
		es.Spec.MaxReplicas = 5
	})

	// Pending lease with different labels — shouldn't match.
	lease := makePendingLease("pending-other", map[string]string{"exporterset": "other-pool"})

	r, c := newReconciler(t, es, makeVTC(), lease)

	reconcileOnce(t, r)

	exporters := listExporters(t, c)
	if len(exporters) != 0 {
		t.Fatalf("expected 0 Exporters (lease doesn't match), got %d", len(exporters))
	}
}

func TestReconcile_demandDriven_ignoresEndedLeases(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 0
		es.Spec.MinAvailableReplicas = 0
		es.Spec.MaxReplicas = 5
	})

	// Ended lease — shouldn't trigger scale-up.
	lease := makePendingLease("ended-1", map[string]string{"exporterset": "demo-set"})
	lease.Status.Ended = true

	r, c := newReconciler(t, es, makeVTC(), lease)

	reconcileOnce(t, r)

	exporters := listExporters(t, c)
	if len(exporters) != 0 {
		t.Fatalf("expected 0 Exporters (lease ended), got %d", len(exporters))
	}
}

func TestReconcile_demandDriven_ignoresAssignedLeases(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 0
		es.Spec.MinAvailableReplicas = 0
		es.Spec.MaxReplicas = 5
	})

	// Already assigned lease — shouldn't trigger scale-up.
	lease := makePendingLease("assigned-1", map[string]string{"exporterset": "demo-set"})
	lease.Status.ExporterRef = &corev1.LocalObjectReference{Name: "some-exporter"}

	r, c := newReconciler(t, es, makeVTC(), lease)

	reconcileOnce(t, r)

	exporters := listExporters(t, c)
	if len(exporters) != 0 {
		t.Fatalf("expected 0 Exporters (lease already assigned), got %d", len(exporters))
	}
}

// --- Lease watch mapping tests ---

func TestFindExporterSetsForLease_matchesTemplateLabels(t *testing.T) {
	es := makeExporterSet()
	r, _ := newReconciler(t, es, makeVTC())

	lease := &jumpstarterdevv1alpha1.Lease{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "test-lease",
			Namespace: nsDefault,
		},
		Spec: jumpstarterdevv1alpha1.LeaseSpec{
			ClientRef: corev1.LocalObjectReference{Name: "client"},
			Selector: metav1.LabelSelector{
				MatchLabels: map[string]string{"exporterset": "demo-set"},
			},
		},
	}

	requests := r.findExporterSetsForLease(context.Background(), lease)
	if len(requests) != 1 {
		t.Fatalf("got %d requests, want 1", len(requests))
	}
	if requests[0].Name != "demo-set" {
		t.Errorf("request name = %q, want demo-set", requests[0].Name)
	}
}

func TestFindExporterSetsForLease_ignoresEndedLease(t *testing.T) {
	es := makeExporterSet()
	r, _ := newReconciler(t, es, makeVTC())

	lease := &jumpstarterdevv1alpha1.Lease{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "ended-lease",
			Namespace: nsDefault,
		},
		Spec: jumpstarterdevv1alpha1.LeaseSpec{
			ClientRef: corev1.LocalObjectReference{Name: "client"},
			Selector: metav1.LabelSelector{
				MatchLabels: map[string]string{"exporterset": "demo-set"},
			},
		},
		Status: jumpstarterdevv1alpha1.LeaseStatus{
			Ended: true,
		},
	}

	requests := r.findExporterSetsForLease(context.Background(), lease)
	if len(requests) != 0 {
		t.Fatalf("got %d requests for ended lease, want 0", len(requests))
	}
}

func TestFindExporterSetsForLease_ignoresNonMatchingSelector(t *testing.T) {
	es := makeExporterSet()
	r, _ := newReconciler(t, es, makeVTC())

	lease := &jumpstarterdevv1alpha1.Lease{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "other-lease",
			Namespace: nsDefault,
		},
		Spec: jumpstarterdevv1alpha1.LeaseSpec{
			ClientRef: corev1.LocalObjectReference{Name: "client"},
			Selector: metav1.LabelSelector{
				MatchLabels: map[string]string{"exporterset": "other-pool"},
			},
		},
	}

	requests := r.findExporterSetsForLease(context.Background(), lease)
	if len(requests) != 0 {
		t.Fatalf("got %d requests for non-matching lease, want 0", len(requests))
	}
}

// --- Status condition tests ---

func TestReconcile_statusCounts_allOnlineNotLeased(t *testing.T) {
	es := reconcileAndGet(t,
		makeExporterSet(),
		makeVTC(),
		makeExporter("exp-1", true, false, true),
		makeExporter("exp-2", true, false, true),
		makePod("pod-1", corev1.PodRunning),
		makePod("pod-2", corev1.PodRunning),
	)

	assertInt32(t, "Replicas", es.Status.Replicas, 2)
	assertInt32(t, "ReadyReplicas", es.Status.ReadyReplicas, 2)
	assertInt32(t, "AvailableReplicas", es.Status.AvailableReplicas, 2)
	assertInt32(t, "UnavailableReplicas", es.Status.UnavailableReplicas, 0)
	assertInt32(t, "LeasedReplicas", es.Status.LeasedReplicas, 0)
	assertInt32(t, "ExportersActive", es.Status.ExportersActive, 0)
	assertInt32(t, "ExportersIdle", es.Status.ExportersIdle, 2)
	assertInt32(t, "ExportersDisabled", es.Status.ExportersDisabled, 0)
	assertInt32(t, "ExportersOffline", es.Status.ExportersOffline, 0)
	assertInt32(t, "PodsRunning", es.Status.PodsRunning, 2)
	assertInt32(t, "PodsPending", es.Status.PodsPending, 0)
}

func TestReconcile_statusCounts_mixedStates(t *testing.T) {
	es := reconcileAndGet(t,
		makeExporterSet(),
		makeVTC(),
		makeExporter("exp-1", true, true, true),
		makeExporter("exp-2", true, false, true),
		makeExporter("exp-3", false, false, true),
		makeExporter("exp-4", true, true, false), // disabled but leased (draining)
		makePod("pod-1", corev1.PodRunning),
		makePod("pod-2", corev1.PodRunning),
		makePod("pod-3", corev1.PodFailed),
		makePod("pod-4", corev1.PodPending),
	)

	assertInt32(t, "Replicas", es.Status.Replicas, 4)
	assertInt32(t, "ReadyReplicas", es.Status.ReadyReplicas, 3)
	assertInt32(t, "AvailableReplicas", es.Status.AvailableReplicas, 1)
	assertInt32(t, "UnavailableReplicas", es.Status.UnavailableReplicas, 1)
	assertInt32(t, "LeasedReplicas", es.Status.LeasedReplicas, 2)
	assertInt32(t, "ExportersActive", es.Status.ExportersActive, 1)
	assertInt32(t, "ExportersIdle", es.Status.ExportersIdle, 1)
	assertInt32(t, "ExportersDisabled", es.Status.ExportersDisabled, 1)
	assertInt32(t, "ExportersOffline", es.Status.ExportersOffline, 1)
	assertInt32(t, "PodsRunning", es.Status.PodsRunning, 2)
	assertInt32(t, "PodsFailed", es.Status.PodsFailed, 1)
	assertInt32(t, "PodsPending", es.Status.PodsPending, 1)
}

func TestReconcile_conditionAvailable_meetsMinReplicas(t *testing.T) {
	es := reconcileAndGet(t,
		makeExporterSet(),
		makeVTC(),
		makeExporter("exp-1", true, false, true),
		makeExporter("exp-2", true, false, true),
	)

	cond := meta.FindStatusCondition(es.Status.Conditions, "Available")
	if cond == nil {
		t.Fatal("Expected Available condition")
	}
	if cond.Status != metav1.ConditionTrue {
		t.Errorf("Available = %v, want True", cond.Status)
	}
	if cond.Reason != "MinimumReplicasAvailable" {
		t.Errorf("Reason = %q, want MinimumReplicasAvailable", cond.Reason)
	}
}

func TestReconcile_conditionAvailable_belowMinReplicas(t *testing.T) {
	es := reconcileAndGet(t,
		makeExporterSet(),
		makeVTC(),
		makeExporter("exp-1", true, false, true),
	)

	cond := meta.FindStatusCondition(es.Status.Conditions, "Available")
	if cond == nil {
		t.Fatal("Expected Available condition")
	}
	if cond.Status != metav1.ConditionFalse {
		t.Errorf("Available = %v, want False", cond.Status)
	}
	if cond.Reason != "MinimumReplicasUnavailable" {
		t.Errorf("Reason = %q, want MinimumReplicasUnavailable", cond.Reason)
	}
}

func TestReconcile_conditionProgressing_podsPending(t *testing.T) {
	es := reconcileAndGet(t,
		makeExporterSet(),
		makeVTC(),
		makeExporter("exp-1", true, false, true),
		makePod("pod-1", corev1.PodRunning),
		makePod("pod-2", corev1.PodPending),
	)

	cond := meta.FindStatusCondition(es.Status.Conditions, "Progressing")
	if cond == nil {
		t.Fatal("Expected Progressing condition")
	}
	if cond.Status != metav1.ConditionTrue {
		t.Errorf("Progressing = %v, want True", cond.Status)
	}
	if cond.Reason != "PodsStarting" {
		t.Errorf("Reason = %q, want PodsStarting", cond.Reason)
	}
}

func TestReconcile_conditionProgressing_allReady(t *testing.T) {
	es := reconcileAndGet(t,
		makeExporterSet(),
		makeVTC(),
		makeExporter("exp-1", true, false, true),
		makeExporter("exp-2", true, false, true),
	)

	cond := meta.FindStatusCondition(es.Status.Conditions, "Progressing")
	if cond == nil {
		t.Fatal("Expected Progressing condition")
	}
	if cond.Status != metav1.ConditionFalse {
		t.Errorf("Progressing = %v, want False", cond.Status)
	}
}

func TestReconcile_conditionDegraded_failedPods(t *testing.T) {
	es := reconcileAndGet(t,
		makeExporterSet(),
		makeVTC(),
		makeExporter("exp-1", true, false, true),
		makeExporter("exp-2", false, false, true),
		makePod("pod-1", corev1.PodRunning),
		makePod("pod-2", corev1.PodFailed),
	)

	cond := meta.FindStatusCondition(es.Status.Conditions, "Degraded")
	if cond == nil {
		t.Fatal("Expected Degraded condition")
	}
	if cond.Status != metav1.ConditionTrue {
		t.Errorf("Degraded = %v, want True", cond.Status)
	}
	if cond.Reason != "PodsFailing" {
		t.Errorf("Reason = %q, want PodsFailing", cond.Reason)
	}
}

func TestReconcile_conditionDegraded_healthy(t *testing.T) {
	es := reconcileAndGet(t,
		makeExporterSet(),
		makeVTC(),
		makeExporter("exp-1", true, false, true),
		makeExporter("exp-2", true, false, true),
		makePod("pod-1", corev1.PodRunning),
		makePod("pod-2", corev1.PodRunning),
	)

	cond := meta.FindStatusCondition(es.Status.Conditions, "Degraded")
	if cond == nil {
		t.Fatal("Expected Degraded condition")
	}
	if cond.Status != metav1.ConditionFalse {
		t.Errorf("Degraded = %v, want False", cond.Status)
	}
}

func TestReconcile_conditionScalingLimited_atMax(t *testing.T) {
	esObj := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MaxReplicas = 2
		es.Spec.MinAvailableReplicas = 2
	})

	es := reconcileAndGet(t,
		esObj,
		makeVTC(),
		makeExporter("exp-1", true, true, true),
		makeExporter("exp-2", true, true, true),
	)

	cond := meta.FindStatusCondition(es.Status.Conditions, "ScalingLimited")
	if cond == nil {
		t.Fatal("Expected ScalingLimited condition")
	}
	if cond.Status != metav1.ConditionTrue {
		t.Errorf("ScalingLimited = %v, want True", cond.Status)
	}
	if cond.Reason != "AtMaxReplicas" {
		t.Errorf("Reason = %q, want AtMaxReplicas", cond.Reason)
	}
}

func TestReconcile_conditionScalingLimited_withinLimits(t *testing.T) {
	es := reconcileAndGet(t,
		makeExporterSet(),
		makeVTC(),
		makeExporter("exp-1", true, false, true),
		makeExporter("exp-2", true, false, true),
	)

	cond := meta.FindStatusCondition(es.Status.Conditions, "ScalingLimited")
	if cond == nil {
		t.Fatal("Expected ScalingLimited condition")
	}
	if cond.Status != metav1.ConditionFalse {
		t.Errorf("ScalingLimited = %v, want False", cond.Status)
	}
}

func TestReconcile_selectorField_populated(t *testing.T) {
	es := reconcileAndGet(t,
		makeExporterSet(),
		makeVTC(),
	)

	if es.Status.Selector != "exporterset=demo-set" {
		t.Errorf("Selector = %q, want %q", es.Status.Selector, "exporterset=demo-set")
	}
}

func TestReconcile_ignoresUnownedPods(t *testing.T) {
	unowned := makePod("unowned-pod", corev1.PodRunning)
	unowned.OwnerReferences = nil

	es := reconcileAndGet(t,
		makeExporterSet(),
		makeVTC(),
		unowned,
	)

	assertInt32(t, "PodsRunning", es.Status.PodsRunning, 0)
}

func TestReconcile_offlineLeasedExporter_notCountedAsActive(t *testing.T) {
	es := reconcileAndGet(t,
		makeExporterSet(),
		makeVTC(),
		makeExporter("exp-online-idle", true, false, true),
		makeExporter("exp-online-leased", true, true, true),
		makeExporter("exp-offline-leased", false, true, true),
	)

	assertInt32(t, "ExportersActive", es.Status.ExportersActive, 1)
	assertInt32(t, "ExportersOffline", es.Status.ExportersOffline, 1)
	assertInt32(t, "ExportersIdle", es.Status.ExportersIdle, 1)
	assertInt32(t, "LeasedReplicas", es.Status.LeasedReplicas, 2)
	assertInt32(t, "UnavailableReplicas", es.Status.UnavailableReplicas, 1)
}

func TestReconcile_disabledExporters_dontInflateUnavailable(t *testing.T) {
	es := reconcileAndGet(t,
		makeExporterSet(),
		makeVTC(),
		makeExporter("exp-1", true, false, true),
		makeExporter("exp-2", true, false, true),
		makeExporter("exp-disabled-offline", false, true, false), // disabled but leased (draining)
		makeExporter("exp-disabled-online", true, true, false),   // disabled but leased (draining)
	)

	assertInt32(t, "Replicas", es.Status.Replicas, 4)
	assertInt32(t, "ReadyReplicas", es.Status.ReadyReplicas, 3)
	assertInt32(t, "UnavailableReplicas", es.Status.UnavailableReplicas, 0)
	assertInt32(t, "ExportersDisabled", es.Status.ExportersDisabled, 2)

	cond := meta.FindStatusCondition(es.Status.Conditions, "Progressing")
	if cond == nil {
		t.Fatal("Expected Progressing condition")
	}
	if cond.Status != metav1.ConditionFalse {
		t.Errorf("Progressing = %v, want False (disabled exporters should not trigger)", cond.Status)
	}

	degraded := meta.FindStatusCondition(es.Status.Conditions, "Degraded")
	if degraded == nil {
		t.Fatal("Expected Degraded condition")
	}
	if degraded.Status != metav1.ConditionFalse {
		t.Errorf("Degraded = %v, want False (disabled exporters should not trigger)", degraded.Status)
	}
}

func TestReconcile_vtcNotFound_updatesAllConditionsAndCounters(t *testing.T) {
	scheme := newScheme(t)
	esObj := makeExporterSet()
	exp1 := makeExporter("exp-1", true, false, true)
	exp2 := makeExporter("exp-2", false, false, true)

	c := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(esObj, makeVTC(), exp1, exp2).
		WithStatusSubresource(&virtualtargetv1alpha1.ExporterSet{}, &jumpstarterdevv1alpha1.Exporter{}).
		Build()
	r := &ExporterSetReconciler{
		Client:      c,
		Scheme:      scheme,
		Provisioner: qemu.New("dev"),
	}
	req := reconcile.Request{
		NamespacedName: types.NamespacedName{Name: "demo-set", Namespace: nsDefault},
	}

	if _, err := r.Reconcile(context.Background(), req); err != nil {
		t.Fatalf("first Reconcile() error = %v", err)
	}

	// Delete VTC to trigger not-found path
	vtc := makeVTC()
	if err := c.Delete(context.Background(), vtc); err != nil {
		t.Fatalf("Delete VTC error = %v", err)
	}

	if _, err := r.Reconcile(context.Background(), req); err != nil {
		t.Fatalf("second Reconcile() error = %v", err)
	}

	var es virtualtargetv1alpha1.ExporterSet
	if err := c.Get(context.Background(),
		types.NamespacedName{Name: "demo-set", Namespace: nsDefault}, &es); err != nil {
		t.Fatalf("Get() error = %v", err)
	}

	avail := meta.FindStatusCondition(es.Status.Conditions, "Available")
	if avail == nil {
		t.Fatal("Expected Available condition")
	}
	if avail.Status != metav1.ConditionFalse {
		t.Errorf("Available = %v, want False", avail.Status)
	}
	if avail.Reason != "VirtualTargetClassNotFound" {
		t.Errorf("Available reason = %q, want VirtualTargetClassNotFound", avail.Reason)
	}

	assertInt32(t, "Replicas", es.Status.Replicas, 2)
	assertInt32(t, "ReadyReplicas", es.Status.ReadyReplicas, 1)
	assertInt32(t, "UnavailableReplicas", es.Status.UnavailableReplicas, 1)

	degraded := meta.FindStatusCondition(es.Status.Conditions, "Degraded")
	if degraded == nil {
		t.Fatal("Expected Degraded condition")
	}
}

// makeExporterWithCredential returns a credentialed "exp-1" exporter
// (as if ExporterReconciler ran first).
func makeExporterWithCredential() *jumpstarterdevv1alpha1.Exporter {
	exp := makeExporter("exp-1", false, false, true)
	exp.Status.Credential = &corev1.LocalObjectReference{Name: "exp-1-exporter"}
	exp.Status.Endpoint = testEndpoint
	return exp
}

// makeCredentialSecret returns the Secret that ExporterReconciler would create
// for the given exporter name.
func makeCredentialSecret(name string) *corev1.Secret {
	return &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{
			Name:      name + "-exporter",
			Namespace: nsDefault,
		},
		Data: map[string][]byte{"token": []byte("test-token-" + name)},
	}
}

func makeCACM() *corev1.ConfigMap {
	return &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{
			Name:      caConfigMapName,
			Namespace: nsDefault,
		},
		Data: map[string]string{
			caConfigMapKey: "-----BEGIN CERTIFICATE-----\ntest\n-----END CERTIFICATE-----\n",
		},
	}
}

func TestEnsureExporterPods_waitingWithoutCredential(t *testing.T) {
	es := makeExporterSet()
	r, _ := newReconciler(t, es, makeVTC(), makeCACM(),
		makeExporter("exp-1", false, false, true),
	)

	reconcileOnce(t, r)

	pods := listPods(t, r.Client)
	if len(pods) != 0 {
		t.Errorf("got %d pods, want 0 (credential not yet issued)", len(pods))
	}
}

func TestEnsureExporterPods_createsPodWhenCredentialReady(t *testing.T) {
	es := makeExporterSet()
	exp := makeExporterWithCredential()
	credSecret := makeCredentialSecret("exp-1")

	r, _ := newReconciler(t, es, makeVTC(), makeCACM(), exp, credSecret)

	reconcileOnce(t, r)

	var secrets corev1.SecretList
	if err := r.List(context.Background(), &secrets,
		client.InNamespace(nsDefault)); err != nil {
		t.Fatal(err)
	}
	configFound := false
	for _, s := range secrets.Items {
		if s.Name == configSecretPrefix+"exp-1" {
			configFound = true
			if _, ok := s.Data[exporterConfigKey]; !ok {
				t.Error("config Secret missing config key")
			}
		}
	}
	if !configFound {
		t.Errorf("expected config Secret %q not found", configSecretPrefix+"exp-1")
	}

	pods := listPods(t, r.Client)
	if len(pods) == 0 {
		t.Error("expected a Pod to be created, got none")
	}
}

func TestEnsureExporterPods_rendersPodBeforeEnrichingConfig(t *testing.T) {
	es := makeExporterSet()
	vtc := makeVTC()
	exp := makeExporterWithCredential()
	credSecret := makeCredentialSecret("exp-1")
	r, _ := newReconciler(t, es, vtc, makeCACM(), exp, credSecret)
	prov := &renderBeforeEnrichProvisioner{Provisioner: r.Provisioner}
	r.Provisioner = prov

	waiting, err := r.ensureExporterPods(
		context.Background(), es, vtc, map[string]any{},
		[]jumpstarterdevv1alpha1.Exporter{*exp}, map[string][]corev1.Pod{},
	)
	if err != nil {
		t.Fatalf("ensureExporterPods() error = %v", err)
	}
	if waiting {
		t.Error("ensureExporterPods() waiting = true with ready credentials")
	}
	if !prov.rendered {
		t.Error("RenderPod() was not called before EnrichExporterExport()")
	}
}

func TestEnsureExporterPods_idempotent(t *testing.T) {
	es := makeExporterSet()
	exp := makeExporterWithCredential()
	credSecret := makeCredentialSecret("exp-1")

	r, _ := newReconciler(t, es, makeVTC(), makeCACM(), exp, credSecret)

	reconcileOnce(t, r)
	reconcileOnce(t, r)

	pods := listPods(t, r.Client)
	if len(pods) != 1 {
		t.Errorf("got %d pods after 2 reconciles, want 1 (idempotent)", len(pods))
	}
}

func TestEnsureExporterPods_configSecretHasEndpointAndToken(t *testing.T) {
	es := makeExporterSet()
	exp := makeExporterWithCredential()
	credSecret := makeCredentialSecret("exp-1")

	r, _ := newReconciler(t, es, makeVTC(), makeCACM(), exp, credSecret)
	reconcileOnce(t, r)

	var secret corev1.Secret
	if err := r.Get(context.Background(),
		types.NamespacedName{Name: configSecretPrefix + "exp-1", Namespace: nsDefault},
		&secret); err != nil {
		t.Fatalf("config Secret not found: %v", err)
	}

	configYAML, ok := secret.Data[exporterConfigKey]
	if !ok {
		t.Fatal("missing config key in config Secret")
	}

	content := string(configYAML)
	for _, want := range []string{
		"apiVersion: jumpstarter.dev/v1alpha1",
		"kind: ExporterConfig",
		"token: test-token-exp-1",
		"endpoint:",
	} {
		if !strings.Contains(content, want) {
			t.Errorf("config YAML missing %q\ngot:\n%s", want, content)
		}
	}
}

func TestEnsureExporterPods_driversAppearedInConfig(t *testing.T) {
	es := makeExporterSet(func(e *virtualtargetv1alpha1.ExporterSet) {
		e.Spec.Template.Spec.Drivers = []virtualtargetv1alpha1.DriverConfig{
			{Name: "qemu", Type: "jumpstarter_driver_qemu.driver.Qemu"},
		}
	})
	exp := makeExporterWithCredential()
	credSecret := makeCredentialSecret("exp-1")

	r, _ := newReconciler(t, es, makeVTC(), makeCACM(), exp, credSecret)
	reconcileOnce(t, r)

	var secret corev1.Secret
	if err := r.Get(context.Background(),
		types.NamespacedName{Name: configSecretPrefix + "exp-1", Namespace: nsDefault},
		&secret); err != nil {
		t.Fatalf("config Secret not found: %v", err)
	}

	content := string(secret.Data[exporterConfigKey])
	if !strings.Contains(content, "qemu:") {
		t.Errorf("expected 'qemu:' in config YAML, got:\n%s", content)
	}
	if !strings.Contains(content, "jumpstarter_driver_qemu.driver.Qemu") {
		t.Errorf("expected Qemu driver type in config YAML, got:\n%s", content)
	}
}

func TestEnsureExporterPods_skipsDisabledExporters(t *testing.T) {
	es := makeExporterSet()
	exp2 := makeExporter("exp-2", false, false, true)
	exp2.Status.Credential = &corev1.LocalObjectReference{Name: "exp-2-exporter"}
	exp2.Status.Endpoint = testEndpoint
	exp2.Spec.Enabled = new(false)
	credSecret := makeCredentialSecret("exp-2")

	r, _ := newReconciler(t, es, makeVTC(), makeCACM(), exp2, credSecret)
	reconcileOnce(t, r)

	pods := listPods(t, r.Client)
	if len(pods) != 0 {
		t.Errorf("got %d pods for disabled exporter, want 0", len(pods))
	}
}

func TestEnsureExporterPods_tokenRotationUpdatesConfigSecret(t *testing.T) {
	es := makeExporterSet()
	exp := makeExporterWithCredential()
	credSecret := makeCredentialSecret("exp-1")

	r, c := newReconciler(t, es, makeVTC(), makeCACM(), exp, credSecret)
	reconcileOnce(t, r)

	// Simulate token rotation.
	var latestCred corev1.Secret
	if err := c.Get(context.Background(),
		types.NamespacedName{Name: "exp-1-exporter", Namespace: nsDefault},
		&latestCred); err != nil {
		t.Fatalf("get credential Secret: %v", err)
	}
	latestCred.Data["token"] = []byte("rotated-token-xyz")
	if err := c.Update(context.Background(), &latestCred); err != nil {
		t.Fatalf("update credential Secret: %v", err)
	}

	reconcileOnce(t, r)

	var configSecret corev1.Secret
	if err := c.Get(context.Background(),
		types.NamespacedName{Name: configSecretPrefix + "exp-1", Namespace: nsDefault},
		&configSecret); err != nil {
		t.Fatalf("config Secret not found: %v", err)
	}

	content := string(configSecret.Data[exporterConfigKey])
	if !strings.Contains(content, "rotated-token-xyz") {
		t.Errorf("config Secret should contain rotated token\ngot:\n%s", content)
	}
	if strings.Contains(content, "test-token-exp-1") {
		t.Errorf("config Secret still contains stale token\ngot:\n%s", content)
	}
}

func TestBuildExportMap_duplicateKey_returnsError(t *testing.T) {
	drivers := []virtualtargetv1alpha1.DriverConfig{
		{Name: "power", Type: "jumpstarter_driver_power.driver.QemuPower"},
		{Name: "power", Type: "jumpstarter_driver_power.driver.QemuPower2"},
	}
	_, err := buildExportMap(drivers)
	if err == nil {
		t.Fatal("expected error for duplicate driver key, got nil")
	}
}

func TestMergeImages_bothNil(t *testing.T) {
	if got := mergeImages(nil, nil); got != nil {
		t.Errorf("mergeImages(nil, nil) = %v, want nil", got)
	}
}

func TestMergeImages_vtcOnly(t *testing.T) {
	vtc := &virtualtargetv1alpha1.ImageOverrides{
		Exporter: &virtualtargetv1alpha1.ImageSpec{Image: "vtc-exporter:1"},
	}
	got := mergeImages(vtc, nil)
	if got.Exporter == nil || got.Exporter.Image != "vtc-exporter:1" {
		t.Errorf("expected vtc exporter image, got %v", got)
	}
}

func TestMergeImages_esOnly(t *testing.T) {
	es := &virtualtargetv1alpha1.ImageOverrides{
		Runtime: &virtualtargetv1alpha1.ImageSpec{Image: "es-runtime:2"},
	}
	got := mergeImages(nil, es)
	if got.Runtime == nil || got.Runtime.Image != "es-runtime:2" {
		t.Errorf("expected es runtime image, got %v", got)
	}
}

func TestMergeImages_esOverridesVtc(t *testing.T) {
	vtc := &virtualtargetv1alpha1.ImageOverrides{
		Exporter: &virtualtargetv1alpha1.ImageSpec{Image: "vtc-exporter:1"},
		Runtime:  &virtualtargetv1alpha1.ImageSpec{Image: "vtc-runtime:1", ImagePullPolicy: corev1.PullAlways},
	}
	es := &virtualtargetv1alpha1.ImageOverrides{
		Runtime: &virtualtargetv1alpha1.ImageSpec{Image: "es-runtime:2"},
	}
	got := mergeImages(vtc, es)
	if got.Exporter == nil || got.Exporter.Image != "vtc-exporter:1" {
		t.Errorf("exporter should come from vtc, got %v", got.Exporter)
	}
	if got.Runtime == nil || got.Runtime.Image != "es-runtime:2" {
		t.Errorf("runtime should be overridden by es, got %v", got.Runtime)
	}
}

// --- client-visible identity labels -----------------------------------------

func TestScaleUp_stampsIdentityLabels(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 1
		es.Spec.MinAvailableReplicas = 0
	})
	r, c := newReconciler(t, es, makeVTC())
	reconcileOnce(t, r)

	exporters := listExporters(t, c)
	if len(exporters) != 1 {
		t.Fatalf("expected 1 exporter, got %d", len(exporters))
	}
	// Set membership otherwise lives only in ownerReferences, which the client
	// API never exposes.
	if got := exporters[0].Labels[virtualtargetv1alpha1.LabelExporterSetName]; got != "demo-set" {
		t.Errorf("%s = %q, want %q", virtualtargetv1alpha1.LabelExporterSetName, got, "demo-set")
	}
	if got := exporters[0].Labels[virtualtargetv1alpha1.LabelVirtualTargetClass]; got != "qemu-class" {
		t.Errorf("%s = %q, want %q", virtualtargetv1alpha1.LabelVirtualTargetClass, got, "qemu-class")
	}
	// The provisioner lives on the class, which a client cannot read.
	if got := exporters[0].Labels[virtualtargetv1alpha1.LabelProvisioner]; got != qemu.ProvisionerName {
		t.Errorf("%s = %q, want %q", virtualtargetv1alpha1.LabelProvisioner, got, qemu.ProvisionerName)
	}
	// Template labels still come through.
	if got := exporters[0].Labels["exporterset"]; got != "demo-set" {
		t.Errorf("template label lost: got %q", got)
	}
}

func TestReconcile_backfillsIdentityLabelsOnExistingExporters(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 1
		es.Spec.MinAvailableReplicas = 0
	})
	// An exporter from before these labels existed.
	existing := makeExporter("demo-set-old", true, false, true)
	delete(existing.Labels, virtualtargetv1alpha1.LabelExporterSetName)

	r, c := newReconciler(t, es, makeVTC(), existing)
	reconcileOnce(t, r)

	var got jumpstarterdevv1alpha1.Exporter
	if err := c.Get(context.Background(),
		types.NamespacedName{Name: "demo-set-old", Namespace: nsDefault}, &got); err != nil {
		t.Fatalf("get exporter: %v", err)
	}
	if got.Labels[virtualtargetv1alpha1.LabelExporterSetName] != "demo-set" {
		t.Errorf("existing exporter not labelled: %v", got.Labels)
	}
	if got.Labels[virtualtargetv1alpha1.LabelVirtualTargetClass] != "qemu-class" {
		t.Errorf("existing exporter missing class label: %v", got.Labels)
	}
	if got.Labels[virtualtargetv1alpha1.LabelProvisioner] != qemu.ProvisionerName {
		t.Errorf("existing exporter missing provisioner label: %v", got.Labels)
	}
}

func TestReconcileExporterLabels_appliesTemplateLabelChanges(t *testing.T) {
	// The template moved the set from rpi4 to rpi5. A lease for board=rpi5 is
	// demand for the set, and an idle member still labelled rpi4 would count
	// toward it without being able to serve it.
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.Template.Metadata.Labels["board"] = "rpi5"
	})
	existing := makeExporter("demo-set-old", true, false, true)
	existing.Labels["board"] = "rpi4"
	existing.Labels["team"] = "lab"

	r, c := newReconciler(t, es, existing)
	if err := r.reconcileExporterLabels(context.Background(), es, listExporters(t, c)); err != nil {
		t.Fatalf("reconcileExporterLabels: %v", err)
	}

	var got jumpstarterdevv1alpha1.Exporter
	if err := c.Get(context.Background(),
		types.NamespacedName{Name: "demo-set-old", Namespace: nsDefault}, &got); err != nil {
		t.Fatalf("get exporter: %v", err)
	}
	if got.Labels["board"] != "rpi5" {
		t.Errorf("template label change not applied to an existing member: %v", got.Labels)
	}
	if got.Labels["team"] != "lab" {
		t.Errorf("a label the template does not list must be kept: %v", got.Labels)
	}
}

func TestReconcileExporterLabels_removesStaleIdentityLabel(t *testing.T) {
	// The set moved to a class whose name can't be a label value; the old
	// class label must not linger on existing exporters.
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.VirtualTargetClassName = strings.Repeat("c", 64)
	})
	existing := makeExporter("demo-set-old", true, false, true)
	existing.Labels[virtualtargetv1alpha1.LabelVirtualTargetClass] = "qemu-class"
	existing.Labels[virtualtargetv1alpha1.LabelExporterSetName] = "demo-set"

	r, c := newReconciler(t, es, existing)
	if err := r.reconcileExporterLabels(context.Background(), es, listExporters(t, c)); err != nil {
		t.Fatalf("reconcileExporterLabels: %v", err)
	}

	var got jumpstarterdevv1alpha1.Exporter
	if err := c.Get(context.Background(),
		types.NamespacedName{Name: "demo-set-old", Namespace: nsDefault}, &got); err != nil {
		t.Fatalf("get exporter: %v", err)
	}
	if v, ok := got.Labels[virtualtargetv1alpha1.LabelVirtualTargetClass]; ok {
		t.Errorf("stale class label should be removed, got %q", v)
	}
	if got.Labels["exporterset"] != "demo-set" {
		t.Errorf("non-identity labels must be preserved: %v", got.Labels)
	}
}

func TestReconcile_selectorConflictingWithIdentityLabelsStopsScaling(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 2
		// Pins a class value the controller will overwrite with "qemu-class".
		es.Spec.Selector.MatchLabels = map[string]string{
			"exporterset": "demo-set",
			virtualtargetv1alpha1.LabelVirtualTargetClass: "something-else",
		}
		es.Spec.Template.Metadata.Labels = map[string]string{
			"exporterset": "demo-set",
			virtualtargetv1alpha1.LabelVirtualTargetClass: "something-else",
		}
	})
	r, c := newReconciler(t, es, makeVTC())
	for range 3 {
		reconcileOnce(t, r)
	}

	if n := len(listExporters(t, c)); n != 0 {
		t.Fatalf("expected no exporters to be created, got %d", n)
	}
	got := getExporterSet(t, c)
	cond := meta.FindStatusCondition(got.Status.Conditions,
		string(virtualtargetv1alpha1.ExporterSetConditionAvailable))
	if cond == nil || cond.Status != metav1.ConditionFalse || cond.Reason != "SelectorMismatch" {
		t.Fatalf("expected Available=False/SelectorMismatch, got %+v", cond)
	}
}

func TestReconcileExporterLabels_continuesPastPatchFailure(t *testing.T) {
	es := makeExporterSet()
	a := makeExporter("demo-set-a", true, false, true)
	b := makeExporter("demo-set-b", true, false, true)

	scheme := newScheme(t)
	patchErr := errors.New("boom")
	c := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(es, makeVTC(), a, b).
		WithInterceptorFuncs(interceptor.Funcs{
			Patch: func(ctx context.Context, cl client.WithWatch, obj client.Object,
				patch client.Patch, opts ...client.PatchOption) error {
				if obj.GetName() == "demo-set-a" {
					return patchErr
				}
				return cl.Patch(ctx, obj, patch, opts...)
			},
		}).
		Build()
	r := &ExporterSetReconciler{Client: c, Scheme: scheme, Provisioner: qemu.New("dev")}

	owned := listExporters(t, c)
	err := r.reconcileExporterLabels(context.Background(), es, owned)
	if !errors.Is(err, patchErr) {
		t.Fatalf("expected the patch error to be returned, got %v", err)
	}

	var got jumpstarterdevv1alpha1.Exporter
	if err := c.Get(context.Background(),
		types.NamespacedName{Name: "demo-set-b", Namespace: nsDefault}, &got); err != nil {
		t.Fatalf("get exporter: %v", err)
	}
	if got.Labels[virtualtargetv1alpha1.LabelExporterSetName] != "demo-set" {
		t.Errorf("exporter after the failed one should still be labelled: %v", got.Labels)
	}
}

func TestIsExporterOffline_noCondition(t *testing.T) {
	exp := &jumpstarterdevv1alpha1.Exporter{
		Status: jumpstarterdevv1alpha1.ExporterStatus{},
	}
	if isExporterOffline(exp, time.Time{}) {
		t.Fatal("expected false when Online condition doesn't exist (exporter never registered)")
	}
}

func TestIsExporterOffline_online(t *testing.T) {
	exp := &jumpstarterdevv1alpha1.Exporter{
		Status: jumpstarterdevv1alpha1.ExporterStatus{
			Conditions: []metav1.Condition{
				{
					Type:   string(jumpstarterdevv1alpha1.ExporterConditionTypeOnline),
					Status: metav1.ConditionTrue,
				},
			},
		},
	}
	if isExporterOffline(exp, time.Time{}) {
		t.Fatal("expected false when exporter is online")
	}
}

func TestIsExporterOffline_offline(t *testing.T) {
	// Seen, then the heartbeat went stale (older than the offline threshold) and
	// the controller flipped Online=False: this is genuinely offline.
	exp := &jumpstarterdevv1alpha1.Exporter{
		Status: jumpstarterdevv1alpha1.ExporterStatus{
			LastSeen: metav1.NewTime(time.Now().Add(-2 * time.Minute)),
			Conditions: []metav1.Condition{
				{
					Type:   string(jumpstarterdevv1alpha1.ExporterConditionTypeOnline),
					Status: metav1.ConditionFalse,
				},
			},
		},
	}
	if !isExporterOffline(exp, time.Time{}) {
		t.Fatal("expected true when exporter was seen and its heartbeat is stale")
	}
}

func TestIsExporterOffline_neverSeen(t *testing.T) {
	// Exporter reconciler sets Online=False immediately; that is not terminal.
	exp := &jumpstarterdevv1alpha1.Exporter{
		Status: jumpstarterdevv1alpha1.ExporterStatus{
			Conditions: []metav1.Condition{
				{
					Type:    string(jumpstarterdevv1alpha1.ExporterConditionTypeOnline),
					Status:  metav1.ConditionFalse,
					Reason:  "Seen",
					Message: "Never seen",
				},
			},
		},
	}
	if isExporterOffline(exp, time.Time{}) {
		t.Fatal("expected false when Online=False but LastSeen is zero (still starting)")
	}
}

// A deployed exporter that never registers must not hold a pool slot forever
// when the deploy is wedged (bad quadlet, controller unreachable). Past the
// startup deadline it is treated as terminal so ExitAndReplace recycles it.
func TestIsExporterOffline_neverSeenPastStartupDeadline(t *testing.T) {
	neverSeen := func(age time.Duration) *jumpstarterdevv1alpha1.Exporter {
		return &jumpstarterdevv1alpha1.Exporter{
			ObjectMeta: metav1.ObjectMeta{
				CreationTimestamp: metav1.NewTime(time.Now().Add(-age)),
			},
			Status: jumpstarterdevv1alpha1.ExporterStatus{
				Conditions: []metav1.Condition{
					{
						Type:    string(jumpstarterdevv1alpha1.ExporterConditionTypeOnline),
						Status:  metav1.ConditionFalse,
						Reason:  "Seen",
						Message: "Never seen",
					},
				},
			},
		}
	}

	if isExporterOffline(neverSeen(exporterStartupDeadline-time.Minute), time.Time{}) {
		t.Fatal("expected false while a never-seen exporter is still inside the startup deadline")
	}
	if !isExporterOffline(neverSeen(exporterStartupDeadline+time.Minute), time.Time{}) {
		t.Fatal("expected true once a never-seen exporter is past the startup deadline")
	}
}

// The startup deadline runs from deployment completion, not CR creation: a
// deploy that itself takes longer than the deadline must not be recycled the
// moment it succeeds, before its first heartbeat.
func TestIsExporterOffline_neverSeenDeadlineFromDeployment(t *testing.T) {
	exp := &jumpstarterdevv1alpha1.Exporter{
		ObjectMeta: metav1.ObjectMeta{
			// Created well before the deadline, as a slow deploy would be.
			CreationTimestamp: metav1.NewTime(time.Now().Add(-3 * exporterStartupDeadline)),
		},
	}
	if isExporterOffline(exp, time.Now().Add(-time.Minute)) {
		t.Fatal("expected false when deployment completed a minute ago, " +
			"even though the CR is old")
	}
	if !isExporterOffline(exp, time.Now().Add(-(exporterStartupDeadline + time.Minute))) {
		t.Fatal("expected true when deployment completed past the startup deadline")
	}
}

// An exporter that reports Offline (graceful shutdown) gets a fresh LastSeen in
// the same status patch that sets Online=False, because ReportStatus treats the
// report itself as the last heartbeat. That is terminal immediately: waiting for
// the heartbeat to age out would hold a dead exporter's slot in a capped pool
// for up to a minute.
func TestIsExporterOffline_explicitOfflineReportIsImmediate(t *testing.T) {
	exp := &jumpstarterdevv1alpha1.Exporter{
		Status: jumpstarterdevv1alpha1.ExporterStatus{
			LastSeen:            metav1.Now(),
			ExporterStatusValue: jumpstarterdevv1alpha1.ExporterStatusOffline,
			StatusMessage:       "Exporter shutting down",
			Conditions: []metav1.Condition{
				{
					Type:    string(jumpstarterdevv1alpha1.ExporterConditionTypeOnline),
					Status:  metav1.ConditionFalse,
					Reason:  "Offline",
					Message: "Exporter shutting down",
				},
			},
		},
	}
	if !isExporterOffline(exp, time.Time{}) {
		t.Fatal("expected true when the exporter explicitly reported Offline, " +
			"even with a fresh LastSeen")
	}
}

// Race: the first heartbeat sets LastSeen to now, but the Online condition is
// still the old "Never seen"/False until a second update flips it to True. The
// exporter is healthy and connecting, not terminal, so it must not be recycled.
func TestIsExporterOffline_justConnectedConditionLagging(t *testing.T) {
	exp := &jumpstarterdevv1alpha1.Exporter{
		Status: jumpstarterdevv1alpha1.ExporterStatus{
			LastSeen: metav1.Now(),
			Conditions: []metav1.Condition{
				{
					Type:    string(jumpstarterdevv1alpha1.ExporterConditionTypeOnline),
					Status:  metav1.ConditionFalse,
					Reason:  "Seen",
					Message: "Never seen",
				},
			},
		},
	}
	if isExporterOffline(exp, time.Time{}) {
		t.Fatal("expected false when LastSeen is fresh but the Online condition " +
			"has not caught up (first-heartbeat race)")
	}
}

func TestTimeToStartupDeadline(t *testing.T) {
	exp := func(created time.Time) *jumpstarterdevv1alpha1.Exporter {
		return &jumpstarterdevv1alpha1.Exporter{
			ObjectMeta: metav1.ObjectMeta{
				CreationTimestamp: metav1.NewTime(created),
			},
		}
	}

	// Deployed 1 minute ago: ~9 minutes remain.
	remaining := timeToStartupDeadline(exp(time.Now()), time.Now().Add(-time.Minute))
	if remaining <= 0 || remaining > exporterStartupDeadline {
		t.Errorf("remaining = %v, want (0, %v]", remaining, exporterStartupDeadline)
	}

	// Deployed past the deadline: non-positive.
	remaining = timeToStartupDeadline(exp(time.Now()), time.Now().Add(-(exporterStartupDeadline + time.Minute)))
	if remaining > 0 {
		t.Errorf("remaining = %v, want <= 0 (past deadline)", remaining)
	}

	// No deployedSince, falls back to creation: created 1 minute ago.
	remaining = timeToStartupDeadline(exp(time.Now().Add(-time.Minute)), time.Time{})
	if remaining <= 0 || remaining > exporterStartupDeadline {
		t.Errorf("remaining (creation fallback) = %v, want (0, %v]", remaining, exporterStartupDeadline)
	}

	// Both zero: returns 0 (cannot compute).
	remaining = timeToStartupDeadline(exp(time.Time{}), time.Time{})
	if remaining != 0 {
		t.Errorf("remaining (both zero) = %v, want 0", remaining)
	}
}

func TestCleanupTerminalExporters_requeueAfterStartupDeadline(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.RecycleStrategy = virtualtargetv1alpha1.RecycleStrategyExitAndReplace
	})

	deployedAt := time.Now().Add(-time.Minute)
	exporter := jumpstarterdevv1alpha1.Exporter{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "demo-set-a",
			Namespace: nsDefault,
		},
	}

	r, _ := newReconciler(t, es, makeVTC())
	r.Provisioner = &mockDeployerProvisioner{
		Provisioner: r.Provisioner,
		deployed:    true,
		deployedAt:  deployedAt,
	}

	deleted, requeueAfter, err := r.cleanupTerminalExporters(
		context.Background(), es, []jumpstarterdevv1alpha1.Exporter{exporter}, nil)
	if err != nil {
		t.Fatal(err)
	}
	if deleted {
		t.Fatal("should not delete an exporter still inside the startup deadline")
	}
	if requeueAfter <= 0 || requeueAfter > exporterStartupDeadline {
		t.Errorf("requeueAfter = %v, want (0, %v]", requeueAfter, exporterStartupDeadline)
	}
}

func TestCleanupTerminalExporters_noRequeueWhenAlreadyOnline(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.RecycleStrategy = virtualtargetv1alpha1.RecycleStrategyExitAndReplace
	})

	exporter := jumpstarterdevv1alpha1.Exporter{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "demo-set-a",
			Namespace: nsDefault,
		},
		Status: jumpstarterdevv1alpha1.ExporterStatus{
			LastSeen: metav1.Now(),
			Conditions: []metav1.Condition{
				{
					Type:   string(jumpstarterdevv1alpha1.ExporterConditionTypeOnline),
					Status: metav1.ConditionTrue,
				},
			},
		},
	}

	r, _ := newReconciler(t, es, makeVTC())
	r.Provisioner = &mockDeployerProvisioner{
		Provisioner: r.Provisioner,
		deployed:    true,
		deployedAt:  time.Now().Add(-time.Minute),
	}

	deleted, requeueAfter, err := r.cleanupTerminalExporters(
		context.Background(), es, []jumpstarterdevv1alpha1.Exporter{exporter}, nil)
	if err != nil {
		t.Fatal(err)
	}
	if deleted {
		t.Fatal("should not delete an online exporter")
	}
	if requeueAfter != 0 {
		t.Errorf("requeueAfter = %v, want 0 (online exporters need no deadline requeue)", requeueAfter)
	}
}

func TestReconcile_requeueAfterCarriedFromCleanup(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 1
		es.Spec.MaxReplicas = 1
		es.Spec.MinAvailableReplicas = 1
		es.Spec.RecycleStrategy = virtualtargetv1alpha1.RecycleStrategyExitAndReplace
	})

	// Never-seen deployed exporter with credentials, so ensureExporterDeployments
	// does NOT set waiting=true (which would mask the cleanup requeue with 5s).
	exp := makeExporter("demo-set-a", false, false, true)
	exp.Status.Credential = &corev1.LocalObjectReference{Name: "demo-set-a-exporter"}
	exp.Status.Endpoint = testEndpoint

	r, _ := newReconciler(t, es, makeVTC(), makeCACM(), exp)
	r.Provisioner = &mockDeployerProvisioner{
		Provisioner: r.Provisioner,
		deployed:    true,
		deployedAt:  time.Now().Add(-time.Minute),
	}

	result := reconcileOnce(t, r)

	// The requeue should be ~9m (10m deadline - 1m elapsed), not 5s from
	// waiting or 0 (dropped). Without the fix that merges cleanupResult into
	// the final Reconcile result, RequeueAfter is 0.
	if result.RequeueAfter < time.Minute || result.RequeueAfter > exporterStartupDeadline {
		t.Errorf("Reconcile RequeueAfter = %v, want [1m, %v] from startup deadline", result.RequeueAfter, exporterStartupDeadline)
	}
}

func TestReconcile_demandDriven_onePendingLeaseCreatesOneExporter(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 0
		es.Spec.MinAvailableReplicas = 0
		es.Spec.MaxReplicas = 5
	})
	lease := makePendingLease("pending-1", map[string]string{"exporterset": "demo-set"})

	r, c := newReconciler(t, es, makeVTC(), lease)

	// The freshly created Exporter stays offline while it boots; the next cycles
	// must count it as capacity for the waiting lease instead of adding more.
	for range 4 {
		reconcileOnce(t, r)
	}

	exporters := listExporters(t, c)
	if len(exporters) != 1 {
		t.Fatalf("expected 1 Exporter for 1 pending lease, got %d", len(exporters))
	}
}

// The lease controller names the one set it is waiting on to provision for a
// lease. Every other set its selector matches must leave it alone, or each of
// them starts an exporter for a lease that can use only one, and a set whose
// policies refuse the client starts one it can never use.
func TestReconcile_demandDriven_ignoresLeaseAssignedToAnotherSet(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 0
		es.Spec.MinAvailableReplicas = 0
		es.Spec.MaxReplicas = 5
	})
	lease := makePendingLease("for-other-set", map[string]string{"exporterset": "demo-set"})
	lease.Status.ExporterSetRef = &corev1.LocalObjectReference{Name: "other-set"}

	r, c := newReconciler(t, es, makeVTC(), lease)

	reconcileOnce(t, r)

	if exporters := listExporters(t, c); len(exporters) != 0 {
		t.Fatalf("expected 0 Exporters for a lease assigned to another set, got %d", len(exporters))
	}
	if requests := r.findExporterSetsForLease(context.Background(), lease); len(requests) != 0 {
		t.Fatalf("got %d requests for a lease assigned to another set, want 0", len(requests))
	}
}

// The set's template can change after the lease controller named the set for
// a lease. Until the lease controller requeues, the lease still names the set,
// and counting it would start an exporter that cannot serve it.
func TestReconcile_demandDriven_ignoresLeaseItNoLongerServes(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 0
		es.Spec.MinAvailableReplicas = 0
		es.Spec.MaxReplicas = 5
	})
	lease := makePendingLease("stale", map[string]string{"exporterset": "old-template"})
	lease.Status.ExporterSetRef = &corev1.LocalObjectReference{Name: es.Name}

	r, c := newReconciler(t, es, makeVTC(), lease)

	reconcileOnce(t, r)

	if exporters := listExporters(t, c); len(exporters) != 0 {
		t.Fatalf("expected 0 Exporters for a lease the set no longer serves, got %d", len(exporters))
	}
}

func TestReconcile_demandDriven_ignoresLeasesPinnedToAnExporter(t *testing.T) {
	es := makeExporterSet(func(es *virtualtargetv1alpha1.ExporterSet) {
		es.Spec.MinReplicas = 0
		es.Spec.MinAvailableReplicas = 0
		es.Spec.MaxReplicas = 5
	})
	// jmp create lease --name <exporter> yields an empty selector and an ExporterRef.
	lease := makePendingLease("pinned-1", nil)
	lease.Spec.ExporterRef = &corev1.LocalObjectReference{Name: "some-physical-board"}

	r, c := newReconciler(t, es, makeVTC(), lease)

	reconcileOnce(t, r)

	exporters := listExporters(t, c)
	if len(exporters) != 0 {
		t.Fatalf("expected 0 Exporters (lease is pinned to a named exporter), got %d", len(exporters))
	}
	if requests := r.findExporterSetsForLease(context.Background(), lease); len(requests) != 0 {
		t.Fatalf("got %d requests for a pinned lease, want 0", len(requests))
	}
}

func TestMergeImages_turn(t *testing.T) {
	vtc := &virtualtargetv1alpha1.ImageOverrides{
		Turn: &virtualtargetv1alpha1.ImageSpec{Image: "class-turn:1", ImagePullPolicy: corev1.PullAlways},
	}
	es := &virtualtargetv1alpha1.ImageOverrides{
		Turn: &virtualtargetv1alpha1.ImageSpec{Image: "set-turn:2", ImagePullPolicy: corev1.PullNever},
	}
	for _, tc := range []struct {
		name string
		set  *virtualtargetv1alpha1.ImageOverrides
		want *virtualtargetv1alpha1.ImageSpec
	}{
		{"inherited", &virtualtargetv1alpha1.ImageOverrides{}, vtc.Turn},
		{"overridden", es, es.Turn},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got := mergeImages(vtc, tc.set)
			if got.Turn == nil || *got.Turn != *tc.want {
				t.Fatalf("TURN merge = %#v", got.Turn)
			}
			got.Turn.Image = "changed"
			if vtc.Turn.Image != "class-turn:1" || es.Turn.Image != "set-turn:2" {
				t.Fatal("merge aliased its input")
			}
		})
	}
}

func TestCuttlefishValidationEvents(t *testing.T) {
	for _, phase := range []string{"config", "pod"} {
		t.Run(phase, func(t *testing.T) {
			es := makeExporterSet()
			es.Spec.Template.Spec.Drivers = []virtualtargetv1alpha1.DriverConfig{{
				Name: "cuttlefish", Type: "jumpstarter_driver_cuttlefish.driver.Cuttlefish",
			}}
			exp := makeExporter("invalid-display", false, false, true)
			credential := &corev1.Secret{
				ObjectMeta: metav1.ObjectMeta{Name: "credentials", Namespace: nsDefault},
				Data:       map[string][]byte{"token": []byte("test-token")},
			}
			exp.Status.Credential = &corev1.LocalObjectReference{Name: credential.Name}
			r, c := newReconciler(t, credential)
			r.Provisioner = cuttlefish.New("dev")
			recorder := record.NewFakeRecorder(1)
			r.Recorder = recorder
			parameters := map[string]any{
				"webrtc_turn": "true", "fetch_images": true,
				"runtime_privileged": true, "service_account_name": "cuttlefish-runtime",
			}
			var err error
			reason := "ExporterConfigFailed"
			if phase == "config" {
				err = r.syncConfigSecret(context.Background(), es, makeVTC(), exp, "", parameters)
			} else {
				reason = "PodRenderFailed"
				err = r.createExporterPod(context.Background(), es, makeVTC(), parameters, nil, exp)
			}
			if err == nil || !strings.Contains(err.Error(), "webrtc_turn must be a boolean") {
				t.Fatalf("validation error = %v", err)
			}
			select {
			case event := <-recorder.Events:
				if !strings.Contains(event, "Warning "+reason) || !strings.Contains(event, "webrtc_turn must be a boolean") {
					t.Fatalf("validation event = %q", event)
				}
			default:
				t.Fatal("validation failure emitted no event")
			}
			if len(listPods(t, c)) != 0 {
				t.Fatal("invalid configuration created a Pod")
			}
		})
	}
}
