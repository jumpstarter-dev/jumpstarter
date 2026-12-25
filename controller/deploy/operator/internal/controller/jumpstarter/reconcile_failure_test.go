/*
Copyright 2025.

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

package jumpstarter

import (
	"context"
	goerrors "errors"
	"strings"
	"time"
	"unicode/utf8"

	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	apiextensionsv1 "k8s.io/apiextensions-apiserver/pkg/apis/apiextensions/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/events"
	"sigs.k8s.io/controller-runtime/pkg/cache"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	operatorv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/deploy/operator/api/v1alpha1"
	"github.com/jumpstarter-dev/jumpstarter/controller/deploy/operator/internal/controller/jumpstarter/endpoints"
)

// A reconcile that returned an error used to skip the status update, so the CR
// kept the conditions of the last pass that completed. Now every pass writes
// status: Ready from the components as they are, Reconciled from the error.
// The suite's envtest does not install the cert-manager CRDs.
var _ = Describe("Jumpstarter Controller — reconcile failures", func() {
	const name = "jumpstarter"

	var (
		namespace string
		recorder  *events.FakeRecorder
	)

	ctx := context.Background()

	BeforeEach(func() {
		ns := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{GenerateName: "reconcile-failure-"}}
		Expect(k8sClient.Create(ctx, ns)).To(Succeed())
		namespace = ns.Name
		recorder = events.NewFakeRecorder(100)
	})

	AfterEach(func() {
		_ = k8sClient.Delete(ctx, &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{Name: namespace}})
	})

	newReconciler := func(c client.Client) *JumpstarterReconciler {
		return &JumpstarterReconciler{
			Client:             c,
			Scheme:             k8sClient.Scheme(),
			Recorder:           recorder,
			EndpointReconciler: endpoints.NewReconciler(c, k8sClient.Scheme(), cfg),
		}
	}

	createJumpstarter := func(certManager bool) {
		Expect(k8sClient.Create(ctx, &operatorv1alpha1.Jumpstarter{
			ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: namespace},
			Spec: operatorv1alpha1.JumpstarterSpec{
				BaseDomain:  "example.com",
				CertManager: operatorv1alpha1.CertManagerConfig{Enabled: certManager},
				Controller: operatorv1alpha1.ControllerConfig{
					Image:    "quay.io/jumpstarter/jumpstarter:latest",
					Replicas: new(int32(1)),
					GRPC: operatorv1alpha1.GRPCConfig{
						Endpoints: []operatorv1alpha1.Endpoint{{Address: "controller"}},
					},
				},
				Routers: operatorv1alpha1.RoutersConfig{
					Image:    "quay.io/jumpstarter/jumpstarter:latest",
					Replicas: new(int32(1)),
					GRPC: operatorv1alpha1.GRPCConfig{
						Endpoints: []operatorv1alpha1.Endpoint{{Address: "router"}},
					},
				},
			},
		})).To(Succeed())
	}

	reconcileWith := func(r *JumpstarterReconciler) (reconcile.Result, error) {
		key := types.NamespacedName{Name: name, Namespace: namespace}
		return r.Reconcile(ctx, reconcile.Request{NamespacedName: key})
	}

	getJumpstarter := func() *operatorv1alpha1.Jumpstarter {
		js := &operatorv1alpha1.Jumpstarter{}
		Expect(k8sClient.Get(ctx, types.NamespacedName{Name: name, Namespace: namespace}, js)).To(Succeed())
		return js
	}

	condition := func(conditionType string) *metav1.Condition {
		return meta.FindStatusCondition(getJumpstarter().Status.Conditions, conditionType)
	}

	// drainEvents returns the events recorded since the last call.
	drainEvents := func() []string {
		var events []string
		for len(recorder.Events) > 0 {
			events = append(events, <-recorder.Events)
		}
		return events
	}

	withReason := func(events []string, reason string) []string {
		var matching []string
		for _, event := range events {
			if strings.Contains(event, " "+reason+" ") {
				matching = append(matching, event)
			}
		}
		return matching
	}

	// serving brings up an installation whose components all report
	// Available, as the Deployment controller would, and the operator has
	// applied: Ready and Reconciled both True.
	serving := func() {
		createJumpstarter(false)
		Expect(reconcileWith(newReconciler(k8sClient))).Error().NotTo(HaveOccurred())

		var deployments appsv1.DeploymentList
		Expect(k8sClient.List(ctx, &deployments, client.InNamespace(namespace))).To(Succeed())
		Expect(deployments.Items).NotTo(BeEmpty())
		for i := range deployments.Items {
			deployment := &deployments.Items[i]
			deployment.Status.Conditions = []appsv1.DeploymentCondition{
				{Type: appsv1.DeploymentAvailable, Status: corev1.ConditionTrue, Reason: "MinimumReplicasAvailable"},
			}
			Expect(k8sClient.Status().Update(ctx, deployment)).To(Succeed())
		}

		Expect(reconcileWith(newReconciler(k8sClient))).Error().NotTo(HaveOccurred())
		Expect(meta.IsStatusConditionTrue(getJumpstarter().Status.Conditions, operatorv1alpha1.ConditionTypeReady)).
			To(BeTrue())
		Expect(meta.IsStatusConditionTrue(getJumpstarter().Status.Conditions, operatorv1alpha1.ConditionTypeReconciled)).
			To(BeTrue())
		drainEvents()
	}

	// failingGet is a client whose Get of the objects that fails matches
	// returns failure, so the reconcile stage that reads them fails.
	failingGet := func(fails func(client.ObjectKey, client.Object) bool, failure error) client.Client {
		watching, err := client.NewWithWatch(cfg, client.Options{Scheme: k8sClient.Scheme()})
		Expect(err).NotTo(HaveOccurred())
		return interceptor.NewClient(watching, interceptor.Funcs{
			Get: func(
				ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption,
			) error {
				if fails(key, obj) {
					return failure
				}
				return c.Get(ctx, key, obj, opts...)
			},
		})
	}

	roles := func(_ client.ObjectKey, obj client.Object) bool {
		_, ok := obj.(*rbacv1.Role)
		return ok
	}

	metricsServices := func(key client.ObjectKey, obj client.Object) bool {
		_, ok := obj.(*corev1.Service)
		return ok && strings.Contains(key.Name, "-metrics-")
	}

	DescribeTable("reports a failed reconcile in Reconciled and leaves Ready to the components",
		func(fails func(client.ObjectKey, client.Object) bool, wantErr string) {
			serving()
			r := newReconciler(failingGet(fails, goerrors.New("apiserver unavailable")))

			result, err := reconcileWith(r)
			Expect(err).To(MatchError(ContainSubstring(wantErr)))
			Expect(result).To(Equal(reconcile.Result{}))

			reconciled := condition(operatorv1alpha1.ConditionTypeReconciled)
			Expect(reconciled.Status).To(Equal(metav1.ConditionFalse))
			Expect(reconciled.Reason).To(Equal(reasonReconcileFailed))
			Expect(reconciled.Message).To(ContainSubstring(wantErr))
			Expect(reconciled.ObservedGeneration).To(Equal(getJumpstarter().Generation))

			By("keeping Ready, because the components still serve")
			ready := condition(operatorv1alpha1.ConditionTypeReady)
			Expect(ready.Status).To(Equal(metav1.ConditionTrue))
			Expect(ready.Reason).To(Equal("AllComponentsReady"))

			By("emitting ReconcileFailed once, not on every retry")
			events := drainEvents()
			Expect(withReason(events, "ReconcileFailed")).To(ConsistOf(ContainSubstring(wantErr)))
			Expect(withReason(events, "DeploymentDegraded")).To(BeEmpty())
			Expect(reconcileWith(r)).Error().To(HaveOccurred())
			Expect(withReason(drainEvents(), "ReconcileFailed")).To(BeEmpty())
		},
		Entry("when a stage stops the reconcile", roles, "reconcile RBAC: apiserver unavailable"),
		Entry("when the optional observability stage fails", metricsServices,
			"observability: metrics services: apiserver unavailable"),
	)

	// The API server rejects an event with a longer note.
	It("cuts a long error to what an event can hold", func() {
		serving()
		failure := goerrors.New(strings.Repeat("é", maxEventNote))

		Expect(reconcileWith(newReconciler(failingGet(roles, failure)))).Error().To(MatchError(failure))

		Expect(condition(operatorv1alpha1.ConditionTypeReconciled).Message).To(ContainSubstring(failure.Error()))
		failed := withReason(drainEvents(), "ReconcileFailed")
		Expect(failed).To(HaveLen(1))
		_, note, _ := strings.Cut(failed[0], "ReconcileFailed ")
		Expect(len(note)).To(BeNumerically("~", maxEventNote, 1))
		Expect(len(note)).To(BeNumerically("<=", maxEventNote))
		Expect(utf8.ValidString(note)).To(BeTrue())
	})

	It("leaves Reconciled alone on a write conflict", func() {
		serving()
		before := condition(operatorv1alpha1.ConditionTypeReconciled)
		conflict := apierrors.NewConflict(
			schema.GroupResource{Group: rbacv1.GroupName, Resource: "roles"}, name,
			goerrors.New("the object has been modified; please apply your changes to the latest version and try again"))

		_, err := reconcileWith(newReconciler(failingGet(roles, conflict)))
		Expect(apierrors.IsConflict(err)).To(BeTrue(), "the conflict is still returned for a retry: %v", err)

		Expect(condition(operatorv1alpha1.ConditionTypeReconciled)).To(Equal(before))
		Expect(withReason(drainEvents(), "ReconcileFailed")).To(BeEmpty())
	})

	It("reports missing cert-manager CRDs in Ready and Reconciled", func() {
		createJumpstarter(true)
		js := getJumpstarter()
		setCondition(js, operatorv1alpha1.ConditionTypeReady, true, "AllComponentsReady", "All components are ready")
		Expect(k8sClient.Status().Update(ctx, js)).To(Succeed())

		_, err := reconcileWith(newReconciler(k8sClient))
		Expect(err).To(MatchError(ContainSubstring("reconcile certificates")))

		Expect(condition(operatorv1alpha1.ConditionTypeCertManagerAvailable).Status).To(Equal(metav1.ConditionFalse))
		Expect(condition(operatorv1alpha1.ConditionTypeReady).Status).To(Equal(metav1.ConditionFalse))
		reconciled := condition(operatorv1alpha1.ConditionTypeReconciled)
		Expect(reconciled.Status).To(Equal(metav1.ConditionFalse))
		Expect(reconciled.Message).To(ContainSubstring("reconcile certificates"))

		By("leaving the condition of a stage that did not run unset")
		Expect(condition(operatorv1alpha1.ConditionTypeServiceMonitorReady)).To(BeNil())
	})

	It("reports a reconcile that completes as Reconciled", func() {
		createJumpstarter(false)

		Expect(reconcileWith(newReconciler(k8sClient))).Error().NotTo(HaveOccurred())

		reconciled := condition(operatorv1alpha1.ConditionTypeReconciled)
		Expect(reconciled.Status).To(Equal(metav1.ConditionTrue))
		Expect(reconciled.Reason).To(Equal(reasonReconcileSucceeded))
		Expect(reconciled.ObservedGeneration).To(Equal(getJumpstarter().Generation))
		Expect(condition(operatorv1alpha1.ConditionTypeServiceMonitorReady)).NotTo(BeNil())
	})

	// The operator reads through the manager's informer cache. Once an
	// informer has started, it keeps serving its last list when the CRD
	// behind it is deleted, so this needs a cache-backed client to fail.
	It("notices cert-manager CRDs removed under a running operator", func() {
		crdScheme := runtime.NewScheme()
		Expect(apiextensionsv1.AddToScheme(crdScheme)).To(Succeed())
		crdClient, err := client.New(cfg, client.Options{Scheme: crdScheme})
		Expect(err).NotTo(HaveOccurred())

		crds := []*apiextensionsv1.CustomResourceDefinition{
			certManagerTestCRD("issuers", "Issuer"),
			certManagerTestCRD("certificates", "Certificate"),
		}
		gone := func(crd *apiextensionsv1.CustomResourceDefinition) func() bool {
			return func() bool {
				return apierrors.IsNotFound(crdClient.Get(ctx, client.ObjectKeyFromObject(crd), crd.DeepCopy()))
			}
		}
		for _, crd := range crds {
			Expect(crdClient.Create(ctx, crd)).To(Succeed())
			// The rest of the suite expects no cert-manager CRDs.
			DeferCleanup(func() {
				_ = crdClient.Delete(ctx, crd)
				Eventually(gone(crd)).WithTimeout(30 * time.Second).Should(BeTrue())
			})
			Eventually(func() bool {
				current := &apiextensionsv1.CustomResourceDefinition{}
				Expect(crdClient.Get(ctx, client.ObjectKeyFromObject(crd), current)).To(Succeed())
				for _, c := range current.Status.Conditions {
					if c.Type == apiextensionsv1.Established && c.Status == apiextensionsv1.ConditionTrue {
						return true
					}
				}
				return false
			}).WithTimeout(10 * time.Second).Should(BeTrue())
		}

		informers, err := cache.New(cfg, cache.Options{Scheme: k8sClient.Scheme()})
		Expect(err).NotTo(HaveOccurred())
		cacheCtx, stopCache := context.WithCancel(ctx)
		DeferCleanup(stopCache)
		go func() {
			defer GinkgoRecover()
			Expect(informers.Start(cacheCtx)).To(Succeed())
		}()
		Expect(informers.WaitForCacheSync(cacheCtx)).To(BeTrue())
		cached, err := client.New(cfg, client.Options{
			Scheme: k8sClient.Scheme(),
			Cache:  &client.CacheOptions{Reader: informers},
		})
		Expect(err).NotTo(HaveOccurred())
		r := newReconciler(cached)

		createJumpstarter(true)
		certManagerAvailable := func() bool {
			js := getJumpstarter()
			Expect(r.updateStatus(ctx, js, nil, nil)).To(Succeed())
			return meta.IsStatusConditionTrue(js.Status.Conditions, operatorv1alpha1.ConditionTypeCertManagerAvailable)
		}
		Eventually(certManagerAvailable).WithTimeout(10 * time.Second).Should(BeTrue())

		for _, crd := range crds {
			Expect(crdClient.Delete(ctx, crd)).To(Succeed())
			Eventually(gone(crd)).WithTimeout(30 * time.Second).Should(BeTrue())
		}
		Eventually(certManagerAvailable).WithTimeout(10 * time.Second).Should(BeFalse())
	})
})

// certManagerTestCRD is a schemaless stand-in for a cert-manager CRD: the
// operator only needs the kind to be served.
func certManagerTestCRD(plural, kind string) *apiextensionsv1.CustomResourceDefinition {
	return &apiextensionsv1.CustomResourceDefinition{
		ObjectMeta: metav1.ObjectMeta{Name: plural + ".cert-manager.io"},
		Spec: apiextensionsv1.CustomResourceDefinitionSpec{
			Group: "cert-manager.io",
			Names: apiextensionsv1.CustomResourceDefinitionNames{
				Plural:   plural,
				Singular: strings.ToLower(kind),
				Kind:     kind,
				ListKind: kind + "List",
			},
			Scope: apiextensionsv1.NamespaceScoped,
			Versions: []apiextensionsv1.CustomResourceDefinitionVersion{{
				Name:    "v1",
				Served:  true,
				Storage: true,
				Schema: &apiextensionsv1.CustomResourceValidation{
					OpenAPIV3Schema: &apiextensionsv1.JSONSchemaProps{Type: "object", XPreserveUnknownFields: new(true)},
				},
			}},
		},
	}
}
