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
	"context"
	"sync"

	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	pb "github.com/jumpstarter-dev/jumpstarter/controller/internal/protocol/jumpstarter/v1"
)

var _ = Describe("ControllerService Integration", func() {
	const (
		testNamespace = "default"
	)

	Context("handleExporterLeaseRelease", func() {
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

		It("should return nil when exporter has no active lease", func() {
			exporter = &jumpstarterdevv1alpha1.Exporter{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "exporter-no-lease",
					Namespace: testNamespace,
				},
				Status: jumpstarterdevv1alpha1.ExporterStatus{
					LeaseRef: nil, // No active lease
				},
			}
			Expect(k8sClient.Create(ctx, exporter)).To(Succeed())

			err := controllerService.handleExporterLeaseRelease(ctx, exporter)
			Expect(err).NotTo(HaveOccurred())
		})

		It("should mark lease for release when exporter has active lease", func() {
			// Create lease first
			lease = &jumpstarterdevv1alpha1.Lease{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "lease-to-release",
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
				ExporterRef: &corev1.LocalObjectReference{Name: "exporter-with-lease"},
				Ended:       false,
			}
			Expect(k8sClient.Status().Update(ctx, lease)).To(Succeed())

			// Create exporter with lease reference
			exporter = &jumpstarterdevv1alpha1.Exporter{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "exporter-with-lease",
					Namespace: testNamespace,
				},
			}
			Expect(k8sClient.Create(ctx, exporter)).To(Succeed())

			exporter.Status.LeaseRef = &corev1.LocalObjectReference{Name: "lease-to-release"}
			Expect(k8sClient.Status().Update(ctx, exporter)).To(Succeed())

			err := controllerService.handleExporterLeaseRelease(ctx, exporter)
			Expect(err).NotTo(HaveOccurred())

			// Verify lease is marked for release
			var updatedLease jumpstarterdevv1alpha1.Lease
			Expect(k8sClient.Get(ctx, types.NamespacedName{
				Namespace: testNamespace,
				Name:      "lease-to-release",
			}, &updatedLease)).To(Succeed())
			Expect(updatedLease.Spec.Release).To(BeTrue())
		})

		It("should return nil when lease is already marked for release", func() {
			// Create lease that's already marked for release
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
				ExporterRef: &corev1.LocalObjectReference{Name: "exporter-lease-releasing"},
				Ended:       false,
			}
			Expect(k8sClient.Status().Update(ctx, lease)).To(Succeed())

			// Create exporter
			exporter = &jumpstarterdevv1alpha1.Exporter{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "exporter-lease-releasing",
					Namespace: testNamespace,
				},
			}
			Expect(k8sClient.Create(ctx, exporter)).To(Succeed())

			exporter.Status.LeaseRef = &corev1.LocalObjectReference{Name: "lease-already-releasing"}
			Expect(k8sClient.Status().Update(ctx, exporter)).To(Succeed())

			err := controllerService.handleExporterLeaseRelease(ctx, exporter)
			Expect(err).NotTo(HaveOccurred())
		})

		It("should return nil when lease is already ended", func() {
			// Create lease that's already ended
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

			// Update lease status to ended
			lease.Status = jumpstarterdevv1alpha1.LeaseStatus{
				ExporterRef: &corev1.LocalObjectReference{Name: "exporter-lease-ended"},
				Ended:       true, // Already ended
			}
			Expect(k8sClient.Status().Update(ctx, lease)).To(Succeed())

			// Create exporter
			exporter = &jumpstarterdevv1alpha1.Exporter{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "exporter-lease-ended",
					Namespace: testNamespace,
				},
			}
			Expect(k8sClient.Create(ctx, exporter)).To(Succeed())

			exporter.Status.LeaseRef = &corev1.LocalObjectReference{Name: "lease-already-ended"}
			Expect(k8sClient.Status().Update(ctx, exporter)).To(Succeed())

			err := controllerService.handleExporterLeaseRelease(ctx, exporter)
			Expect(err).NotTo(HaveOccurred())
		})

		It("should return error when lease is not held by the exporter", func() {
			// Create lease held by a different exporter
			lease = &jumpstarterdevv1alpha1.Lease{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "lease-wrong-owner",
					Namespace: testNamespace,
				},
				Spec: jumpstarterdevv1alpha1.LeaseSpec{
					ClientRef: corev1.LocalObjectReference{Name: "test-client"},
					Selector:  metav1.LabelSelector{MatchLabels: map[string]string{"test": "true"}},
				},
			}
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())

			// Lease is held by a different exporter
			lease.Status = jumpstarterdevv1alpha1.LeaseStatus{
				ExporterRef: &corev1.LocalObjectReference{Name: "different-exporter"},
				Ended:       false,
			}
			Expect(k8sClient.Status().Update(ctx, lease)).To(Succeed())

			// Create exporter that thinks it has the lease
			exporter = &jumpstarterdevv1alpha1.Exporter{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "exporter-wrong-owner",
					Namespace: testNamespace,
				},
			}
			Expect(k8sClient.Create(ctx, exporter)).To(Succeed())

			exporter.Status.LeaseRef = &corev1.LocalObjectReference{Name: "lease-wrong-owner"}
			Expect(k8sClient.Status().Update(ctx, exporter)).To(Succeed())

			err := controllerService.handleExporterLeaseRelease(ctx, exporter)
			Expect(err).To(HaveOccurred())
			Expect(err.Error()).To(ContainSubstring("not held by exporter"))
		})

		It("should return error when lease ExporterRef is nil", func() {
			// Create lease with no exporter reference
			lease = &jumpstarterdevv1alpha1.Lease{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "lease-no-exporter-ref",
					Namespace: testNamespace,
				},
				Spec: jumpstarterdevv1alpha1.LeaseSpec{
					ClientRef: corev1.LocalObjectReference{Name: "test-client"},
					Selector:  metav1.LabelSelector{MatchLabels: map[string]string{"test": "true"}},
				},
			}
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())

			// Lease has no ExporterRef set (nil)
			lease.Status = jumpstarterdevv1alpha1.LeaseStatus{
				ExporterRef: nil,
				Ended:       false,
			}
			Expect(k8sClient.Status().Update(ctx, lease)).To(Succeed())

			// Create exporter that thinks it has the lease
			exporter = &jumpstarterdevv1alpha1.Exporter{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "exporter-nil-ref",
					Namespace: testNamespace,
				},
			}
			Expect(k8sClient.Create(ctx, exporter)).To(Succeed())

			exporter.Status.LeaseRef = &corev1.LocalObjectReference{Name: "lease-no-exporter-ref"}
			Expect(k8sClient.Status().Update(ctx, exporter)).To(Succeed())

			err := controllerService.handleExporterLeaseRelease(ctx, exporter)
			Expect(err).To(HaveOccurred())
			Expect(err.Error()).To(ContainSubstring("not held by exporter"))
		})
	})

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
})

// Exporter status writes decide on the state they read (the session epoch, the
// last report applied), so they must not land on a state that changed in
// between. Each case lets a competing call complete between a call's read and
// its write, a window only the API server's optimistic lock closes.
var _ = Describe("Exporter session fencing", func() {
	const (
		available  = pb.ExporterStatus_EXPORTER_STATUS_AVAILABLE
		leaseReady = pb.ExporterStatus_EXPORTER_STATUS_LEASE_READY
	)
	var exporter *jumpstarterdevv1alpha1.Exporter
	rpcCtx := exporterRPCContext(ctx)

	// service authenticates every call as the exporter and talks to the API
	// server through c.
	service := func(c client.WithWatch) *ControllerService {
		return &ControllerService{
			Client: c,
			Authn:  &passingAuthenticator{userName: "test-user"},
			Authz:  passingAuthorizer{},
			Attr:   &exporterAttributesGetter{namespace: exporter.Namespace, name: exporter.Name},
		}
	}
	// competingWith returns a client that runs competing right before the
	// first status write it sends.
	competingWith := func(competing func()) client.WithWatch {
		var once sync.Once
		return interceptor.NewClient(k8sClient, interceptor.Funcs{
			SubResourcePatch: func(ctx context.Context, c client.Client, subResource string, obj client.Object,
				patch client.Patch, opts ...client.SubResourcePatchOption) error {
				once.Do(competing)
				return c.SubResource(subResource).Patch(ctx, obj, patch, opts...)
			},
		})
	}
	stored := func() jumpstarterdevv1alpha1.ExporterStatus {
		var current jumpstarterdevv1alpha1.Exporter
		Expect(k8sClient.Get(ctx, client.ObjectKeyFromObject(exporter), &current)).To(Succeed())
		return current.Status
	}
	register := func() int64 {
		registration, err := service(k8sClient).Register(rpcCtx, &pb.RegisterRequest{})
		Expect(err).NotTo(HaveOccurred())
		return registration.SessionEpoch
	}

	BeforeEach(func() {
		exporter = &jumpstarterdevv1alpha1.Exporter{
			ObjectMeta: metav1.ObjectMeta{GenerateName: "fenced-", Namespace: "default"},
		}
		Expect(k8sClient.Create(ctx, exporter)).To(Succeed())
	})

	AfterEach(func() {
		Expect(k8sClient.Delete(ctx, exporter)).To(Succeed())
	})

	It("refuses a report whose write races a newer one", func() {
		epoch := register()
		late := service(competingWith(func() {
			_, err := service(k8sClient).ReportStatus(rpcCtx, fencedReport(epoch, 2, available))
			Expect(err).NotTo(HaveOccurred())
		}))

		_, err := late.ReportStatus(rpcCtx, fencedReport(epoch, 1, leaseReady))

		Expect(status.Code(err)).To(Equal(codes.FailedPrecondition))
		Expect(stored().ExporterStatusValue).To(Equal(jumpstarterdevv1alpha1.ExporterStatusAvailable))
		Expect(stored().Session.ReportSequence).To(Equal(int64(2)))
	})

	It("refuses a report whose write races the Unregister that ends its session", func() {
		epoch := register()
		_, err := service(k8sClient).ReportStatus(rpcCtx, fencedReport(epoch, 1, available))
		Expect(err).NotTo(HaveOccurred())
		late := service(competingWith(func() {
			_, err := service(k8sClient).Unregister(rpcCtx, &pb.UnregisterRequest{SessionEpoch: epoch})
			Expect(err).NotTo(HaveOccurred())
		}))

		_, err = late.ReportStatus(rpcCtx, fencedReport(epoch, 2, available))

		Expect(status.Code(err)).To(Equal(codes.FailedPrecondition))
		Expect(stored().ExporterStatusValue).To(Equal(jumpstarterdevv1alpha1.ExporterStatusOffline))
	})

	It("gives concurrent registrations different epochs", func() {
		var competing int64
		racing := service(competingWith(func() { competing = register() }))

		registration, err := racing.Register(rpcCtx, &pb.RegisterRequest{})

		Expect(err).NotTo(HaveOccurred())
		Expect(registration.SessionEpoch).NotTo(Equal(competing))
		Expect(stored().Session.Epoch).To(Equal(registration.SessionEpoch))
	})

	It("keeps the Unregister of a process replaced meanwhile from taking the exporter offline", func() {
		epoch := register()
		_, err := service(k8sClient).ReportStatus(rpcCtx, fencedReport(epoch, 1, available))
		Expect(err).NotTo(HaveOccurred())
		replaced := service(competingWith(func() { register() }))

		_, err = replaced.Unregister(rpcCtx, &pb.UnregisterRequest{SessionEpoch: epoch})

		Expect(status.Code(err)).To(Equal(codes.FailedPrecondition))
		Expect(stored().ExporterStatusValue).To(Equal(jumpstarterdevv1alpha1.ExporterStatusAvailable))
	})
})
