/*
Copyright 2024.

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

package service

import (
	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"

	"sigs.k8s.io/controller-runtime/pkg/cache/informertest"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	pb "github.com/jumpstarter-dev/jumpstarter/controller/internal/protocol/jumpstarter/v1"
)

var _ = Describe("ControllerService Integration", func() {
	const (
		testNamespace = "default"
	)

	Context("releaseLeaseAsExporter", func() {
		var (
			controllerService *ControllerService
			exporter          *jumpstarterdevv1alpha1.Exporter
			lease             *jumpstarterdevv1alpha1.Lease
		)

		BeforeEach(func() {
			controllerService = &ControllerService{
				Client: k8sClient,
			}
		})

		AfterEach(func() {
			// Clean up resources
			if exporter != nil {
				_ = k8sClient.Delete(ctx, exporter)
			}
			if lease != nil {
				_ = k8sClient.Delete(ctx, lease)
			}
		})

		It("should release lease when called by owning exporter", func() {
			// Create lease
			lease = &jumpstarterdevv1alpha1.Lease{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "lease-release-by-exporter",
					Namespace: testNamespace,
				},
				Spec: jumpstarterdevv1alpha1.LeaseSpec{
					ClientRef: corev1.LocalObjectReference{Name: "test-client"},
					Selector:  metav1.LabelSelector{MatchLabels: map[string]string{"test": "true"}},
					Release:   false,
				},
			}
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())

			// Update lease status to have ExporterRef
			lease.Status = jumpstarterdevv1alpha1.LeaseStatus{
				ExporterRef: &corev1.LocalObjectReference{Name: "test-exporter"},
				Ended:       false,
			}
			Expect(k8sClient.Status().Update(ctx, lease)).To(Succeed())

			// Create exporter
			exporter = &jumpstarterdevv1alpha1.Exporter{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "test-exporter",
					Namespace: testNamespace,
				},
			}
			Expect(k8sClient.Create(ctx, exporter)).To(Succeed())

			// Call releaseLeaseAsExporter
			req := &pb.ReleaseLeaseRequest{Name: "lease-release-by-exporter"}
			resp, err := controllerService.releaseLeaseAsExporter(ctx, exporter, req)
			Expect(err).NotTo(HaveOccurred())
			Expect(resp).NotTo(BeNil())

			// Verify lease was marked for release
			var updatedLease jumpstarterdevv1alpha1.Lease
			Expect(k8sClient.Get(ctx, types.NamespacedName{
				Namespace: testNamespace,
				Name:      "lease-release-by-exporter",
			}, &updatedLease)).To(Succeed())
			Expect(updatedLease.Spec.Release).To(BeTrue())
		})

		It("should return permission denied when exporter doesn't own lease", func() {
			// Create lease owned by different exporter
			lease = &jumpstarterdevv1alpha1.Lease{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "lease-owned-by-other",
					Namespace: testNamespace,
				},
				Spec: jumpstarterdevv1alpha1.LeaseSpec{
					ClientRef: corev1.LocalObjectReference{Name: "test-client"},
					Selector:  metav1.LabelSelector{MatchLabels: map[string]string{"test": "true"}},
					Release:   false,
				},
			}
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())

			// Update lease status with different exporter
			lease.Status = jumpstarterdevv1alpha1.LeaseStatus{
				ExporterRef: &corev1.LocalObjectReference{Name: "other-exporter"},
				Ended:       false,
			}
			Expect(k8sClient.Status().Update(ctx, lease)).To(Succeed())

			// Create exporter
			exporter = &jumpstarterdevv1alpha1.Exporter{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "test-exporter",
					Namespace: testNamespace,
				},
			}
			Expect(k8sClient.Create(ctx, exporter)).To(Succeed())

			// Call releaseLeaseAsExporter
			req := &pb.ReleaseLeaseRequest{Name: "lease-owned-by-other"}
			_, err := controllerService.releaseLeaseAsExporter(ctx, exporter, req)
			Expect(err).To(HaveOccurred())
			Expect(err.Error()).To(ContainSubstring("not held by exporter"))
		})

		It("should be idempotent when lease already marked for release", func() {
			// Create lease already marked for release
			lease = &jumpstarterdevv1alpha1.Lease{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "lease-already-releasing",
					Namespace: testNamespace,
				},
				Spec: jumpstarterdevv1alpha1.LeaseSpec{
					ClientRef: corev1.LocalObjectReference{Name: "test-client"},
					Selector:  metav1.LabelSelector{MatchLabels: map[string]string{"test": "true"}},
					Release:   true, // Already marked for release
				},
			}
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())

			// Update lease status
			lease.Status = jumpstarterdevv1alpha1.LeaseStatus{
				ExporterRef: &corev1.LocalObjectReference{Name: "test-exporter"},
				Ended:       false,
			}
			Expect(k8sClient.Status().Update(ctx, lease)).To(Succeed())

			// Create exporter
			exporter = &jumpstarterdevv1alpha1.Exporter{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "test-exporter",
					Namespace: testNamespace,
				},
			}
			Expect(k8sClient.Create(ctx, exporter)).To(Succeed())

			// Call releaseLeaseAsExporter
			req := &pb.ReleaseLeaseRequest{Name: "lease-already-releasing"}
			resp, err := controllerService.releaseLeaseAsExporter(ctx, exporter, req)
			Expect(err).NotTo(HaveOccurred())
			Expect(resp).NotTo(BeNil())
		})

		It("should be idempotent when lease already ended", func() {
			// Create ended lease
			lease = &jumpstarterdevv1alpha1.Lease{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "lease-already-ended",
					Namespace: testNamespace,
				},
				Spec: jumpstarterdevv1alpha1.LeaseSpec{
					ClientRef: corev1.LocalObjectReference{Name: "test-client"},
					Selector:  metav1.LabelSelector{MatchLabels: map[string]string{"test": "true"}},
					Release:   false,
				},
			}
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())

			// Update lease status as ended
			lease.Status = jumpstarterdevv1alpha1.LeaseStatus{
				ExporterRef: &corev1.LocalObjectReference{Name: "test-exporter"},
				Ended:       true, // Already ended
			}
			Expect(k8sClient.Status().Update(ctx, lease)).To(Succeed())

			// Create exporter
			exporter = &jumpstarterdevv1alpha1.Exporter{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "test-exporter",
					Namespace: testNamespace,
				},
			}
			Expect(k8sClient.Create(ctx, exporter)).To(Succeed())

			// Call releaseLeaseAsExporter
			req := &pb.ReleaseLeaseRequest{Name: "lease-already-ended"}
			resp, err := controllerService.releaseLeaseAsExporter(ctx, exporter, req)
			Expect(err).NotTo(HaveOccurred())
			Expect(resp).NotTo(BeNil())
		})
	})

	// The cache can still hold a lease after the API server has replaced it
	// with another under the same name. A release_lease report for the cached
	// lease must not release its replacement.
	Context("ReportStatus releasing a lease recreated under its name", func() {
		var (
			exporter *jumpstarterdevv1alpha1.Exporter
			lease    *jumpstarterdevv1alpha1.Lease
		)

		AfterEach(func() {
			_ = k8sClient.Delete(ctx, exporter)
			_ = k8sClient.Delete(ctx, lease)
		})

		It("leaves the replacement alone", func() {
			exporter = &jumpstarterdevv1alpha1.Exporter{
				ObjectMeta: metav1.ObjectMeta{Name: "test-exporter", Namespace: testNamespace},
			}
			Expect(k8sClient.Create(ctx, exporter)).To(Succeed())
			lease = &jumpstarterdevv1alpha1.Lease{
				ObjectMeta: metav1.ObjectMeta{Name: "lease-recreated", Namespace: testNamespace},
				Spec: jumpstarterdevv1alpha1.LeaseSpec{
					ClientRef: corev1.LocalObjectReference{Name: "test-client"},
					Selector:  metav1.LabelSelector{MatchLabels: map[string]string{"test": "true"}},
				},
			}
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			lease.Status.ExporterRef = &corev1.LocalObjectReference{Name: "other-exporter"}
			Expect(k8sClient.Status().Update(ctx, lease)).To(Succeed())

			predecessor := lease.DeepCopy()
			predecessor.UID = "predecessor"
			predecessor.ResourceVersion = ""
			predecessor.Status.ExporterRef = &corev1.LocalObjectReference{Name: exporter.Name}
			cached := fake.NewClientBuilder().WithScheme(k8sClient.Scheme()).WithObjects(predecessor).
				WithIndex(&jumpstarterdevv1alpha1.Lease{}, leaseAssignedExporterField, leaseAssignedExporter).Build()
			svc := &ControllerService{
				Client: k8sClient,
				Cache:  statusTestCache{FakeInformers: &informertest.FakeInformers{Scheme: k8sClient.Scheme()}, store: cached},
				Authn:  &passingAuthenticator{userName: "test-user"},
				Authz:  passingAuthorizer{},
				Attr:   &exporterAttributesGetter{namespace: testNamespace, name: exporter.Name},
			}
			_, err := svc.ReportStatus(ctx, &pb.ReportStatusRequest{
				Status: pb.ExporterStatus_EXPORTER_STATUS_AVAILABLE, ReleaseLease: new(true),
			})
			Expect(err).NotTo(HaveOccurred())

			Expect(k8sClient.Get(ctx, client.ObjectKeyFromObject(lease), lease)).To(Succeed())
			Expect(lease.Spec.Release).To(BeFalse())
		})
	})
})
