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

package controller

import (
	"context"
	"fmt"
	"slices"
	"time"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	virtualtargetv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/virtualtarget/v1alpha1"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/oidc"
	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"
	corev1 "k8s.io/api/core/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	k8serrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/labels"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/rest"
	"sigs.k8s.io/controller-runtime/pkg/cache"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
	"sigs.k8s.io/controller-runtime/pkg/event"
	"sigs.k8s.io/controller-runtime/pkg/predicate"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"
)

const (
	lease1Name = "lease1"
	lease2Name = "lease2"
	lease3Name = "lease3"
)

var leaseDutA2Sec = &jumpstarterdevv1alpha1.Lease{
	ObjectMeta: metav1.ObjectMeta{
		Name:      "lease1",
		Namespace: "default",
	},
	Spec: jumpstarterdevv1alpha1.LeaseSpec{
		ClientRef: corev1.LocalObjectReference{
			Name: testClient.Name,
		},
		Selector: metav1.LabelSelector{
			MatchLabels: map[string]string{
				"dut": "a",
			},
		},
		Duration: &metav1.Duration{
			Duration: 2 * time.Second,
		},
	},
}
var _ = Describe("Lease Controller", func() {
	BeforeEach(func() {
		createExporters(context.Background(), testExporter1DutA, testExporter2DutA, testExporter3DutB)
		setExporterOnlineConditions(context.Background(), testExporter1DutA.Name, metav1.ConditionTrue)
		setExporterOnlineConditions(context.Background(), testExporter2DutA.Name, metav1.ConditionTrue)
		setExporterOnlineConditions(context.Background(), testExporter3DutB.Name, metav1.ConditionTrue)
	})
	AfterEach(func() {
		ctx := context.Background()
		deleteExporters(ctx, testExporter1DutA, testExporter2DutA, testExporter3DutB)
		deleteLeases(ctx, lease1Name, lease2Name, lease3Name)
	})

	When("trying to lease with an empty selector", func() {
		It("should fail right away", func() {
			lease := leaseDutA2Sec.DeepCopy()
			lease.Spec.Selector.MatchLabels = nil

			ctx := context.Background()
			err := k8sClient.Create(ctx, lease)
			Expect(err).To(HaveOccurred())
			Expect(err.Error()).To(ContainSubstring("one of selector or exporterRef.name is required"))
		})
	})

	When("trying to lease with a requested exporter and empty selector", func() {
		It("should acquire the requested exporter", func() {
			lease := leaseDutA2Sec.DeepCopy()
			lease.Spec.Selector.MatchLabels = nil
			lease.Spec.ExporterRef = &corev1.LocalObjectReference{Name: testExporter1DutA.Name}

			ctx := context.Background()
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).NotTo(BeNil())
			Expect(updatedLease.Status.ExporterRef.Name).To(Equal(testExporter1DutA.Name))
			Expect(meta.IsStatusConditionTrue(
				updatedLease.Status.Conditions,
				string(jumpstarterdevv1alpha1.LeaseConditionTypeReady),
			)).To(BeTrue())
		})
	})

	When("trying to lease with a missing requested exporter", func() {
		It("should be unsatisfiable with ExporterNotFound reason", func() {
			lease := leaseDutA2Sec.DeepCopy()
			lease.Spec.Selector.MatchLabels = nil
			lease.Spec.ExporterRef = &corev1.LocalObjectReference{Name: "does-not-exist"}

			ctx := context.Background()
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).To(BeNil())
			condition := meta.FindStatusCondition(
				updatedLease.Status.Conditions,
				string(jumpstarterdevv1alpha1.LeaseConditionTypeUnsatisfiable),
			)
			Expect(condition).NotTo(BeNil())
			Expect(condition.Reason).To(Equal("ExporterNotFound"))
			Expect(meta.IsStatusConditionTrue(
				updatedLease.Status.Conditions,
				string(jumpstarterdevv1alpha1.LeaseConditionTypePending),
			)).To(BeFalse())
		})
	})

	When("trying to lease with requested exporter that does not match selector", func() {
		It("should fail with SelectorMismatch reason", func() {
			lease := leaseDutA2Sec.DeepCopy()
			lease.Spec.Selector.MatchLabels["dut"] = "b"
			lease.Spec.ExporterRef = &corev1.LocalObjectReference{Name: testExporter1DutA.Name}

			ctx := context.Background()
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).To(BeNil())
			condition := meta.FindStatusCondition(
				updatedLease.Status.Conditions,
				string(jumpstarterdevv1alpha1.LeaseConditionTypeUnsatisfiable),
			)
			Expect(condition).NotTo(BeNil())
			Expect(condition.Reason).To(Equal("SelectorMismatch"))
		})
	})

	When("trying to lease an available exporter", func() {
		It("should acquire lease right away", func() {
			lease := leaseDutA2Sec.DeepCopy()

			ctx := context.Background()
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).NotTo(BeNil())
			Expect(updatedLease.Status.ExporterRef.Name).To(BeElementOf([]string{testExporter1DutA.Name, testExporter2DutA.Name}))
			Expect(updatedLease.Status.BeginTime).NotTo(BeNil())

			updatedExporter := getExporter(ctx, updatedLease.Status.ExporterRef.Name)
			Expect(updatedExporter.Status.LeaseRef).NotTo(BeNil())
			Expect(updatedExporter.Status.LeaseRef.Name).To(Equal(lease.Name))
		})

		It("should be released after the lease time", func() {
			lease := leaseDutA2Sec.DeepCopy()
			lease.Spec.Duration = &metav1.Duration{Duration: 100 * time.Millisecond}

			ctx := context.Background()
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).NotTo(BeNil())

			exporterName := updatedLease.Status.ExporterRef.Name

			// Poll until lease expires
			Eventually(func() bool {
				_ = reconcileLease(ctx, lease)
				updatedLease = getLease(ctx, lease.Name)
				return updatedLease.Status.Ended
			}).WithTimeout(2000 * time.Millisecond).WithPolling(50 * time.Millisecond).Should(BeTrue())

			// exporter is retained for record purposes
			Expect(updatedLease.Status.ExporterRef).NotTo(BeNil())

			// the exporter should have no lease mark on status
			updatedExporter := getExporter(ctx, exporterName)
			Expect(updatedExporter.Status.LeaseRef).To(BeNil())

		})
	})

	When("trying to lease a non existing exporter", func() {
		It("should fail right away without policy descriptions", func() {
			lease := leaseDutA2Sec.DeepCopy()
			lease.Spec.Selector.MatchLabels["dut"] = "does-not-exist"

			ctx := context.Background()
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).To(BeNil())

			condition := meta.FindStatusCondition(updatedLease.Status.Conditions, string(jumpstarterdevv1alpha1.LeaseConditionTypeUnsatisfiable))
			Expect(condition).NotTo(BeNil())
			Expect(condition.Status).To(Equal(metav1.ConditionTrue))
			// Without policies, the message should not contain "Matching policies:"
			Expect(condition.Message).NotTo(ContainSubstring("Matching policies:"))
		})
	})

	When("trying to lease approved exporters that are offline", func() {
		It("should set status to pending with offline reason", func() {
			lease := leaseDutA2Sec.DeepCopy()

			ctx := context.Background()

			// Create a policy that approves the exporters
			policy := &jumpstarterdevv1alpha1.ExporterAccessPolicy{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "test-policy",
					Namespace: "default",
				},
				Spec: jumpstarterdevv1alpha1.ExporterAccessPolicySpec{
					ExporterSelector: metav1.LabelSelector{
						MatchLabels: map[string]string{
							"dut": "a",
						},
					},
					Policies: []jumpstarterdevv1alpha1.Policy{
						{
							Priority: 0,
							From: []jumpstarterdevv1alpha1.From{
								{
									ClientSelector: metav1.LabelSelector{
										MatchLabels: map[string]string{
											"name": "client",
										},
									},
								},
							},
						},
					},
				},
			}
			Expect(k8sClient.Create(ctx, policy)).To(Succeed())
			DeferCleanup(func() { Expect(k8sClient.Delete(ctx, policy)).To(Succeed()) })

			// Set exporters offline while they are approved by policy
			setExporterOnlineConditions(ctx, testExporter1DutA.Name, metav1.ConditionFalse)
			setExporterOnlineConditions(ctx, testExporter2DutA.Name, metav1.ConditionFalse)

			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).To(BeNil())

			Expect(meta.IsStatusConditionTrue(
				updatedLease.Status.Conditions,
				string(jumpstarterdevv1alpha1.LeaseConditionTypePending),
			)).To(BeTrue())

			// Check that the condition has the correct reason
			condition := meta.FindStatusCondition(updatedLease.Status.Conditions, string(jumpstarterdevv1alpha1.LeaseConditionTypePending))
			Expect(condition).NotTo(BeNil())
			Expect(condition.Reason).To(Equal("Offline"))
			// The example exporter name must survive the online filter
			Expect(condition.Message).To(MatchRegexp(
				`^While there are 2 available exporters \(i\.e\. exporter[12]-dut-a\), none of them are online$`))
		})
	})

	When("trying to lease exporters that match selector but are not approved by any policy", func() {
		It("should set status to unsatisfiable with NoAccess reason", func() {
			lease := leaseDutA2Sec.DeepCopy()

			ctx := context.Background()

			// Create a policy that does NOT approve the exporters (different client selector)
			policy := &jumpstarterdevv1alpha1.ExporterAccessPolicy{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "test-policy",
					Namespace: "default",
				},
				Spec: jumpstarterdevv1alpha1.ExporterAccessPolicySpec{
					ExporterSelector: metav1.LabelSelector{
						MatchLabels: map[string]string{
							"dut": "a",
						},
					},
					Policies: []jumpstarterdevv1alpha1.Policy{
						{
							Description: "Requires different-client label",
							Priority:    0,
							From: []jumpstarterdevv1alpha1.From{
								{
									ClientSelector: metav1.LabelSelector{
										MatchLabels: map[string]string{
											"name": "different-client", // Different from testClient
										},
									},
								},
							},
						},
					},
				},
			}
			Expect(k8sClient.Create(ctx, policy)).To(Succeed())
			DeferCleanup(func() { Expect(k8sClient.Delete(ctx, policy)).To(Succeed()) })

			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).To(BeNil())

			Expect(meta.IsStatusConditionTrue(
				updatedLease.Status.Conditions,
				string(jumpstarterdevv1alpha1.LeaseConditionTypeUnsatisfiable),
			)).To(BeTrue())

			// Check that the condition has the correct reason
			condition := meta.FindStatusCondition(updatedLease.Status.Conditions, string(jumpstarterdevv1alpha1.LeaseConditionTypeUnsatisfiable))
			Expect(condition).NotTo(BeNil())
			Expect(condition.Reason).To(Equal("NoAccess"))
			Expect(condition.Message).To(ContainSubstring("none of them are approved by any policy"))
			Expect(condition.Message).To(ContainSubstring("Requires different-client label"))
		})
	})

	When("trying to lease with multiple policies containing descriptions, none matching client", func() {
		It("should include all policy descriptions in the unsatisfiable message", func() {
			lease := leaseDutA2Sec.DeepCopy()

			ctx := context.Background()

			// Create two policies with different descriptions, neither matching testClient
			policy1 := &jumpstarterdevv1alpha1.ExporterAccessPolicy{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "test-policy-admin",
					Namespace: "default",
				},
				Spec: jumpstarterdevv1alpha1.ExporterAccessPolicySpec{
					ExporterSelector: metav1.LabelSelector{
						MatchLabels: map[string]string{"dut": "a"},
					},
					Policies: []jumpstarterdevv1alpha1.Policy{
						{
							Description: "Administrators only",
							Priority:    20,
							From: []jumpstarterdevv1alpha1.From{{
								ClientSelector: metav1.LabelSelector{
									MatchLabels: map[string]string{"role": "admin"},
								},
							}},
						},
					},
				},
			}
			policy2 := &jumpstarterdevv1alpha1.ExporterAccessPolicy{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "test-policy-ci",
					Namespace: "default",
				},
				Spec: jumpstarterdevv1alpha1.ExporterAccessPolicySpec{
					ExporterSelector: metav1.LabelSelector{
						MatchLabels: map[string]string{"dut": "a"},
					},
					Policies: []jumpstarterdevv1alpha1.Policy{
						{
							Description: "CI pipelines only",
							Priority:    5,
							From: []jumpstarterdevv1alpha1.From{{
								ClientSelector: metav1.LabelSelector{
									MatchLabels: map[string]string{"role": "ci"},
								},
							}},
						},
					},
				},
			}
			Expect(k8sClient.Create(ctx, policy1)).To(Succeed())
			DeferCleanup(func() { Expect(k8sClient.Delete(ctx, policy1)).To(Succeed()) })
			Expect(k8sClient.Create(ctx, policy2)).To(Succeed())
			DeferCleanup(func() { Expect(k8sClient.Delete(ctx, policy2)).To(Succeed()) })

			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).To(BeNil())

			condition := meta.FindStatusCondition(updatedLease.Status.Conditions, string(jumpstarterdevv1alpha1.LeaseConditionTypeUnsatisfiable))
			Expect(condition).NotTo(BeNil())
			Expect(condition.Reason).To(Equal("NoAccess"))
			Expect(condition.Message).To(ContainSubstring("Administrators only"))
			Expect(condition.Message).To(ContainSubstring("CI pipelines only"))
			Expect(condition.Message).To(ContainSubstring(";"))
		})
	})

	When("trying to lease with policies where some have empty descriptions", func() {
		It("should only include non-empty descriptions in the unsatisfiable message", func() {
			lease := leaseDutA2Sec.DeepCopy()

			ctx := context.Background()

			policy := &jumpstarterdevv1alpha1.ExporterAccessPolicy{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "test-policy-mixed",
					Namespace: "default",
				},
				Spec: jumpstarterdevv1alpha1.ExporterAccessPolicySpec{
					ExporterSelector: metav1.LabelSelector{
						MatchLabels: map[string]string{"dut": "a"},
					},
					Policies: []jumpstarterdevv1alpha1.Policy{
						{
							Description: "VIP access rule",
							Priority:    10,
							From: []jumpstarterdevv1alpha1.From{{
								ClientSelector: metav1.LabelSelector{
									MatchLabels: map[string]string{"role": "vip"},
								},
							}},
						},
						{
							// No description
							Priority: 1,
							From: []jumpstarterdevv1alpha1.From{{
								ClientSelector: metav1.LabelSelector{
									MatchLabels: map[string]string{"role": "other"},
								},
							}},
						},
					},
				},
			}
			Expect(k8sClient.Create(ctx, policy)).To(Succeed())
			DeferCleanup(func() { Expect(k8sClient.Delete(ctx, policy)).To(Succeed()) })

			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			condition := meta.FindStatusCondition(updatedLease.Status.Conditions, string(jumpstarterdevv1alpha1.LeaseConditionTypeUnsatisfiable))
			Expect(condition).NotTo(BeNil())
			Expect(condition.Reason).To(Equal("NoAccess"))
			// Only the non-empty description is listed: no empty entry or dangling separator
			Expect(condition.Message).To(HaveSuffix("Matching policies: VIP access rule"))
		})
	})

	When("trying to lease with a policy that has descriptions and matches the client", func() {
		It("should acquire the lease successfully regardless of description", func() {
			lease := leaseDutA2Sec.DeepCopy()

			ctx := context.Background()

			policy := &jumpstarterdevv1alpha1.ExporterAccessPolicy{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "test-policy-matching",
					Namespace: "default",
				},
				Spec: jumpstarterdevv1alpha1.ExporterAccessPolicySpec{
					ExporterSelector: metav1.LabelSelector{
						MatchLabels: map[string]string{"dut": "a"},
					},
					Policies: []jumpstarterdevv1alpha1.Policy{
						{
							Description: "Standard access for registered clients",
							Priority:    10,
							From: []jumpstarterdevv1alpha1.From{{
								ClientSelector: metav1.LabelSelector{
									MatchLabels: map[string]string{"name": "client"}, // Matches testClient
								},
							}},
						},
					},
				},
			}
			Expect(k8sClient.Create(ctx, policy)).To(Succeed())
			DeferCleanup(func() { Expect(k8sClient.Delete(ctx, policy)).To(Succeed()) })

			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).NotTo(BeNil())
			Expect(updatedLease.Status.Priority).To(Equal(10))
			Expect(meta.IsStatusConditionTrue(
				updatedLease.Status.Conditions,
				string(jumpstarterdevv1alpha1.LeaseConditionTypeReady),
			)).To(BeTrue())
		})
	})

	createPolicy := func(ctx context.Context, name string, match map[string]string, priority int, spot bool) {
		GinkgoHelper()
		policy := &jumpstarterdevv1alpha1.ExporterAccessPolicy{
			ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: "default"},
			Spec: jumpstarterdevv1alpha1.ExporterAccessPolicySpec{
				ExporterSelector: metav1.LabelSelector{MatchLabels: match},
				Policies: []jumpstarterdevv1alpha1.Policy{{
					Priority:   priority,
					SpotAccess: spot,
					From: []jumpstarterdevv1alpha1.From{{
						ClientSelector: metav1.LabelSelector{MatchLabels: map[string]string{"name": "client"}},
					}},
				}},
			},
		}
		Expect(k8sClient.Create(ctx, policy)).To(Succeed())
		DeferCleanup(func() { Expect(k8sClient.Delete(ctx, policy)).To(Succeed()) })
	}

	It("draws only from distinct exporters tied for highest priority", func() {
		ctx := context.Background()
		createPolicy(ctx, "high", map[string]string{"dut": "a"}, 10, false)
		createPolicy(ctx, "duplicate", map[string]string{"dut": "a"}, 10, false)
		createPolicy(ctx, "low", map[string]string{"dut": "b"}, 5, false)
		r := &LeaseReconciler{Client: k8sClient, APIReader: k8sClient, Scheme: k8sClient.Scheme()}

		// Exercise every possible draw with all three exporters ready.
		for index, want := range []string{testExporter1DutA.Name, testExporter2DutA.Name} {
			lease := leaseDutA2Sec.DeepCopy()
			lease.Spec.Selector = metav1.LabelSelector{MatchExpressions: []metav1.LabelSelectorRequirement{{
				Key: "dut", Operator: metav1.LabelSelectorOpExists,
			}}}
			var drawSize int
			wait, err := r.reconcileStatusExporterRef(ctx, &reconcile.Result{}, lease, func(n int) int {
				drawSize = n
				return index
			})
			Expect(err).NotTo(HaveOccurred())
			Expect(wait).To(BeNil())
			Expect(drawSize).To(Equal(2))
			Expect(lease.Status.ExporterRef).To(Equal(&corev1.LocalObjectReference{Name: want}))
			Expect(lease.Status.Priority).To(Equal(10))
		}
	})

	When("the highest priority exporter is already leased", func() {
		It("should lease the next available exporter from a lower priority group", func() {
			ctx := context.Background()
			exporter1 := getExporter(ctx, testExporter1DutA.Name)
			exporter1.Labels["tier"] = "high"
			Expect(k8sClient.Update(ctx, exporter1)).To(Succeed())
			createPolicy(ctx, "high", map[string]string{"tier": "high"}, 10, false)
			createPolicy(ctx, "low", map[string]string{"dut": "a"}, 5, false)

			// Pin the first lease to the high priority exporter
			lease1 := leaseDutA2Sec.DeepCopy()
			lease1.Name = lease1Name
			lease1.Spec.Duration = &metav1.Duration{Duration: 30 * time.Second}
			lease1.Spec.ExporterRef = &corev1.LocalObjectReference{Name: testExporter1DutA.Name}
			Expect(k8sClient.Create(ctx, lease1)).To(Succeed())
			_ = reconcileLease(ctx, lease1)

			updatedLease1 := getLease(ctx, lease1Name)
			Expect(updatedLease1.Status.ExporterRef.Name).To(Equal(testExporter1DutA.Name))
			Expect(updatedLease1.Status.Priority).To(Equal(10))

			// The second lease must fall back to the lower priority exporter
			lease2 := leaseDutA2Sec.DeepCopy()
			lease2.Name = lease2Name
			lease2.Spec.Duration = &metav1.Duration{Duration: 30 * time.Second}
			Expect(k8sClient.Create(ctx, lease2)).To(Succeed())
			_ = reconcileLease(ctx, lease2)

			updatedLease2 := getLease(ctx, lease2Name)
			Expect(updatedLease2.Status.ExporterRef.Name).To(Equal(testExporter2DutA.Name))
			Expect(updatedLease2.Status.Priority).To(Equal(5))

			// Assignment is stable across further reconciles
			_ = reconcileLease(ctx, lease2)
			Expect(getLease(ctx, lease2Name).Status.ExporterRef.Name).To(Equal(testExporter2DutA.Name))
		})
	})

	It("waits for a non-spot exporter to finish cleanup when a spot exporter is ready", func() {
		ctx := context.Background()
		exporter1 := getExporter(ctx, testExporter1DutA.Name)
		exporter1.Labels["tier"] = "regular"
		Expect(k8sClient.Update(ctx, exporter1)).To(Succeed())
		createPolicy(ctx, "regular", map[string]string{"tier": "regular"}, 10, false)
		createPolicy(ctx, "spot", map[string]string{"dut": "a"}, 10, true)
		setExporterNotReady(ctx, exporter1.Name, jumpstarterdevv1alpha1.ExporterStatusAfterLeaseHook)

		lease := leaseDutA2Sec.DeepCopy()
		Expect(k8sClient.Create(ctx, lease)).To(Succeed())
		result := reconcileLease(ctx, lease)
		Expect(result.RequeueAfter).To(BeNumerically(">", 0))

		pending := getLease(ctx, lease.Name)
		Expect(pending.Status.ExporterRef).To(BeNil())
		Expect(pending.Status.Ended).To(BeFalse())
		condition := meta.FindStatusCondition(pending.Status.Conditions, string(jumpstarterdevv1alpha1.LeaseConditionTypePending))
		Expect(condition).NotTo(BeNil())
		Expect(condition.Status).To(Equal(metav1.ConditionTrue))
		Expect(condition.Reason).To(Equal("NotReady"))

		setExporterOnlineConditions(ctx, exporter1.Name, metav1.ConditionTrue)
		_ = reconcileLease(ctx, lease)
		acquired := getLease(ctx, lease.Name)
		Expect(acquired.Status.ExporterRef).To(Equal(&corev1.LocalObjectReference{Name: exporter1.Name}))
		Expect(acquired.Status.SpotAccess).To(BeFalse())
		Expect(meta.FindStatusCondition(acquired.Status.Conditions, string(jumpstarterdevv1alpha1.LeaseConditionTypePending))).To(BeNil())
	})

	When("trying to lease exporters, and some matching exporters are online and while others are offline", func() {
		It("should acquire lease for the online exporters", func() {
			lease := leaseDutA2Sec.DeepCopy()

			ctx := context.Background()

			setExporterOnlineConditions(ctx, testExporter1DutA.Name, metav1.ConditionFalse)

			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).NotTo(BeNil())
			Expect(updatedLease.Status.ExporterRef.Name).To(BeElementOf([]string{testExporter2DutA.Name}))
			Expect(updatedLease.Status.BeginTime).NotTo(BeNil())

			updatedExporter := getExporter(ctx, updatedLease.Status.ExporterRef.Name)
			Expect(updatedExporter.Status.LeaseRef).NotTo(BeNil())
			Expect(updatedExporter.Status.LeaseRef.Name).To(Equal(lease.Name))
		})
	})

	When("trying to lease exporters that are online but not ready (e.g., running afterLease hook)", func() {
		It("should set status to pending with NotReady reason", func() {
			lease := leaseDutA2Sec.DeepCopy()

			ctx := context.Background()

			// Set both matching exporters to online but in AfterLeaseHook status
			// (simulates exporter cleaning up from a previous lease)
			setExporterNotReady(ctx, testExporter1DutA.Name, jumpstarterdevv1alpha1.ExporterStatusAfterLeaseHook)
			setExporterNotReady(ctx, testExporter2DutA.Name, jumpstarterdevv1alpha1.ExporterStatusBeforeLeaseHook)

			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			result := reconcileLease(ctx, lease)

			// Should requeue to retry later
			Expect(result.RequeueAfter).To(Equal(time.Second))

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).To(BeNil())

			Expect(meta.IsStatusConditionTrue(
				updatedLease.Status.Conditions,
				string(jumpstarterdevv1alpha1.LeaseConditionTypePending),
			)).To(BeTrue())

			condition := meta.FindStatusCondition(updatedLease.Status.Conditions, string(jumpstarterdevv1alpha1.LeaseConditionTypePending))
			Expect(condition).NotTo(BeNil())
			Expect(condition.Reason).To(Equal("NotReady"))
			Expect(condition.Message).To(ContainSubstring("none are ready"))
		})
	})

	When("trying to lease exporters where some are online+ready and others are online+not-ready", func() {
		It("should only lease from the ready exporter", func() {
			lease := leaseDutA2Sec.DeepCopy()

			ctx := context.Background()

			// exporter1 is still cleaning up, exporter2 is available
			setExporterNotReady(ctx, testExporter1DutA.Name, jumpstarterdevv1alpha1.ExporterStatusAfterLeaseHook)

			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).NotTo(BeNil())
			Expect(updatedLease.Status.ExporterRef.Name).To(Equal(testExporter2DutA.Name))
		})
	})

	When("an exporter still owes the afterLease hook of its previous lease", func() {
		It("should not be leased while it records its lease hooks, whatever status it reported", func() {
			lease := leaseDutA2Sec.DeepCopy()

			ctx := context.Background()

			// Both report Available, as a status sent before the record changed can
			// arrive after it; exporter1 (first by name) still owes cleanup.
			setExporterLeaseHooks(ctx, testExporter1DutA.Name, true, nil)
			setExporterLeaseHooks(ctx, testExporter2DutA.Name, true,
				&jumpstarterdevv1alpha1.LeaseHookStatus{
					Phase: jumpstarterdevv1alpha1.LeaseHookPhaseSucceeded, LastTransitionTime: metav1.Now(),
				})

			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).NotTo(BeNil())
			Expect(updatedLease.Status.ExporterRef.Name).To(Equal(testExporter2DutA.Name))
		})

		It("should be leased once it no longer records its lease hooks, as after a rollback", func() {
			lease := leaseDutA2Sec.DeepCopy()

			ctx := context.Background()

			setExporterLeaseHooks(ctx, testExporter1DutA.Name, false, nil)
			setExporterLeaseHooks(ctx, testExporter2DutA.Name, false, nil)

			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).NotTo(BeNil())
			Expect(updatedLease.Status.ExporterRef.Name).To(BeElementOf([]string{testExporter1DutA.Name, testExporter2DutA.Name}))
		})
	})

	When("trying to lease a busy exporter", func() {
		It("should not be acquired", func() {
			lease := leaseDutA2Sec.DeepCopy()
			lease.Spec.Selector.MatchLabels["dut"] = "b"

			ctx := context.Background()
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).NotTo(BeNil())
			Expect(updatedLease.Status.ExporterRef.Name).To(Equal(testExporter3DutB.Name))

			updatedExporter := getExporter(ctx, updatedLease.Status.ExporterRef.Name)
			Expect(updatedExporter.Status.LeaseRef).NotTo(BeNil())
			Expect(updatedExporter.Status.LeaseRef.Name).To(Equal(lease.Name))

			// create another lease that attempts to acquire the only dut b exporter
			// which is already leased
			lease2 := leaseDutA2Sec.DeepCopy()
			lease2.Name = lease2Name
			lease2.Spec.Selector.MatchLabels["dut"] = "b"
			Expect(k8sClient.Create(ctx, lease2)).To(Succeed())
			_ = reconcileLease(ctx, lease2)

			updatedLease = getLease(ctx, lease2Name)
			Expect(updatedLease.Status.ExporterRef).To(BeNil())

			Expect(meta.IsStatusConditionTrue(
				updatedLease.Status.Conditions,
				string(jumpstarterdevv1alpha1.LeaseConditionTypePending),
			)).To(BeTrue())

			// Check that the condition has the correct reason and message format
			condition := meta.FindStatusCondition(updatedLease.Status.Conditions, string(jumpstarterdevv1alpha1.LeaseConditionTypePending))
			Expect(condition).NotTo(BeNil())
			Expect(condition.Reason).To(Equal("NotAvailable"))
			// The example exporter name must survive the leased filter
			Expect(condition.Message).To(Equal(
				"There are 1 approved exporters, (i.e. exporter3-dut-b) but all of them are already leased"))
		})

		It("should be acquired, and stop being pending, when a valid exporter lease times out", func() {
			lease := leaseDutA2Sec.DeepCopy()
			lease.Spec.Selector.MatchLabels["dut"] = "b"
			lease.Spec.Duration = &metav1.Duration{Duration: 500 * time.Millisecond}

			ctx := context.Background()
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).NotTo(BeNil())
			Expect(updatedLease.Status.ExporterRef.Name).To(Equal(testExporter3DutB.Name))

			updatedExporter := getExporter(ctx, updatedLease.Status.ExporterRef.Name)
			Expect(updatedExporter.Status.LeaseRef).NotTo(BeNil())
			Expect(updatedExporter.Status.LeaseRef.Name).To(Equal(lease.Name))

			// create another lease that attempts to acquire the only dut b exporter
			// which is already leased
			lease2 := leaseDutA2Sec.DeepCopy()
			lease2.Name = lease2Name
			lease2.Spec.Selector.MatchLabels["dut"] = "b"
			Expect(k8sClient.Create(ctx, lease2)).To(Succeed())
			_ = reconcileLease(ctx, lease2)

			updatedLease = getLease(ctx, lease2Name)
			Expect(updatedLease.Status.ExporterRef).To(BeNil())
			Expect(meta.IsStatusConditionTrue(updatedLease.Status.Conditions,
				string(jumpstarterdevv1alpha1.LeaseConditionTypePending))).To(BeTrue())

			// Poll until first lease expires and second lease acquires exporter
			Eventually(func() bool {
				_ = reconcileLease(ctx, lease)
				_ = reconcileLease(ctx, lease2)
				updatedLease = getLease(ctx, lease2Name)
				return updatedLease.Status.ExporterRef != nil
			}).WithTimeout(2500 * time.Millisecond).WithPolling(50 * time.Millisecond).Should(BeTrue())

			Expect(meta.IsStatusConditionTrue(updatedLease.Status.Conditions,
				string(jumpstarterdevv1alpha1.LeaseConditionTypeReady))).To(BeTrue())
			Expect(meta.FindStatusCondition(updatedLease.Status.Conditions,
				string(jumpstarterdevv1alpha1.LeaseConditionTypePending))).To(BeNil())
		})
	})

	When("releasing a lease early", func() {
		It("should release the lease and exporter right away", func() {
			lease := leaseDutA2Sec.DeepCopy()

			ctx := context.Background()
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).NotTo(BeNil())

			exporterName := updatedLease.Status.ExporterRef.Name

			// release the lease early
			// TODO: through the API we cannot set the status condition, we get this through the RPC,
			// we should consider adding a flag on the spec to do this, or look at the duration too
			updatedLease.Spec.Release = true

			Expect(k8sClient.Update(ctx, updatedLease)).To(Succeed())

			_ = reconcileLease(ctx, updatedLease)

			updatedLease = getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).NotTo(BeNil())
			Expect(updatedLease.Status.Ended).To(BeTrue())

			updatedExporter := getExporter(ctx, exporterName)
			Expect(updatedExporter.Status.LeaseRef).To(BeNil())
		})
	})

	When("trying to lease a disabled exporter by ExporterRef", func() {
		It("should fail with ExporterDisabled reason and helpful message", func() {
			ctx := context.Background()
			setExporterEnabled(ctx, testExporter1DutA.Name, false)

			lease := leaseDutA2Sec.DeepCopy()
			lease.Spec.Selector.MatchLabels = nil
			lease.Spec.ExporterRef = &corev1.LocalObjectReference{Name: testExporter1DutA.Name}

			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).To(BeNil())
			condition := meta.FindStatusCondition(
				updatedLease.Status.Conditions,
				string(jumpstarterdevv1alpha1.LeaseConditionTypeUnsatisfiable),
			)
			Expect(condition).NotTo(BeNil())
			Expect(condition.Reason).To(Equal("ExporterDisabled"))
			Expect(condition.Message).To(ContainSubstring("is disabled"))
			Expect(condition.Message).To(ContainSubstring("allowDisabled"))
			Expect(condition.Message).To(ContainSubstring("--allow-disabled"))

			// Restore for subsequent tests
			setExporterEnabled(ctx, testExporter1DutA.Name, true)
		})
	})

	When("trying to lease a disabled exporter with allowDisabled", func() {
		It("should succeed when ExporterRef and AllowDisabled are set", func() {
			ctx := context.Background()
			setExporterEnabled(ctx, testExporter1DutA.Name, false)

			lease := leaseDutA2Sec.DeepCopy()
			lease.Spec.Selector.MatchLabels = nil
			lease.Spec.ExporterRef = &corev1.LocalObjectReference{Name: testExporter1DutA.Name}
			lease.Spec.AllowDisabled = true

			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).NotTo(BeNil())
			Expect(updatedLease.Status.ExporterRef.Name).To(Equal(testExporter1DutA.Name))

			// Restore for subsequent tests
			setExporterEnabled(ctx, testExporter1DutA.Name, true)
		})
	})

	When("trying to lease a disabled exporter with a selector and allowDisabled", func() {
		It("should succeed when Selector and AllowDisabled are set", func() {
			ctx := context.Background()
			setExporterEnabled(ctx, testExporter1DutA.Name, false)
			setExporterEnabled(ctx, testExporter2DutA.Name, false)

			lease := leaseDutA2Sec.DeepCopy()
			lease.Spec.ExporterRef = nil
			lease.Spec.AllowDisabled = true

			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).NotTo(BeNil())

			// Restore for subsequent tests
			setExporterEnabled(ctx, testExporter1DutA.Name, true)
			setExporterEnabled(ctx, testExporter2DutA.Name, true)
		})
	})

	When("trying to lease with selector and some exporters disabled", func() {
		It("should skip disabled exporters and lease an enabled one", func() {
			ctx := context.Background()
			// Disable one of the two dut=a exporters
			setExporterEnabled(ctx, testExporter1DutA.Name, false)

			lease := leaseDutA2Sec.DeepCopy()

			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).NotTo(BeNil())
			// Should only get the enabled exporter
			Expect(updatedLease.Status.ExporterRef.Name).To(Equal(testExporter2DutA.Name))

			// Restore for subsequent tests
			setExporterEnabled(ctx, testExporter1DutA.Name, true)
		})

		It("should be unsatisfiable when all matching exporters are disabled", func() {
			ctx := context.Background()
			setExporterEnabled(ctx, testExporter1DutA.Name, false)
			setExporterEnabled(ctx, testExporter2DutA.Name, false)

			lease := leaseDutA2Sec.DeepCopy()

			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).To(BeNil())
			condition := meta.FindStatusCondition(
				updatedLease.Status.Conditions,
				string(jumpstarterdevv1alpha1.LeaseConditionTypeUnsatisfiable),
			)
			Expect(condition).NotTo(BeNil())
			Expect(condition.Reason).To(Equal("AllDisabled"))

			// Restore for subsequent tests
			setExporterEnabled(ctx, testExporter1DutA.Name, true)
			setExporterEnabled(ctx, testExporter2DutA.Name, true)
		})
	})
})

var testExporter1DutA = &jumpstarterdevv1alpha1.Exporter{
	ObjectMeta: metav1.ObjectMeta{
		Name:      "exporter1-dut-a",
		Namespace: "default",
		Labels: map[string]string{
			"dut": "a",
		},
	},
}

var testExporter2DutA = &jumpstarterdevv1alpha1.Exporter{
	ObjectMeta: metav1.ObjectMeta{
		Name:      "exporter2-dut-a",
		Namespace: "default",
		Labels: map[string]string{
			"dut": "a",
		},
	},
}

var testExporter3DutB = &jumpstarterdevv1alpha1.Exporter{
	ObjectMeta: metav1.ObjectMeta{
		Name:      "exporter3-dut-b",
		Namespace: "default",
		Labels: map[string]string{
			"dut": "b",
		},
	},
}

func setExporterOnlineConditions(ctx context.Context, name string, status metav1.ConditionStatus) {
	exporter := getExporter(ctx, name)
	meta.SetStatusCondition(&exporter.Status.Conditions, metav1.Condition{
		Type:   string(jumpstarterdevv1alpha1.ExporterConditionTypeRegistered),
		Status: status,
		Reason: "dummy",
	})
	meta.SetStatusCondition(&exporter.Status.Conditions, metav1.Condition{
		Type:   string(jumpstarterdevv1alpha1.ExporterConditionTypeOnline),
		Status: status,
		Reason: "dummy",
	})
	if status == metav1.ConditionTrue {
		exporter.Status.Devices = []jumpstarterdevv1alpha1.Device{{}}
		exporter.Status.LastSeen = metav1.Now()
		exporter.Status.ExporterStatusValue = jumpstarterdevv1alpha1.ExporterStatusAvailable
		exporter.Status.StatusMessage = "Available for leasing"
	} else {
		exporter.Status.Devices = nil
		exporter.Status.LastSeen = metav1.NewTime(metav1.Now().Add(-time.Minute * 2))
		exporter.Status.ExporterStatusValue = jumpstarterdevv1alpha1.ExporterStatusOffline
		exporter.Status.StatusMessage = "Offline"
	}
	Expect(k8sClient.Status().Update(ctx, exporter)).To(Succeed())
}

// setExporterEnabled updates an exporter's spec.enabled field.
func setExporterEnabled(ctx context.Context, name string, enabled bool) {
	exporter := getExporter(ctx, name)
	exporter.Spec.Enabled = &enabled
	Expect(k8sClient.Update(ctx, exporter)).To(Succeed())
}

// setExporterNotReady sets an exporter as online and registered but NOT ready
// for leasing (e.g., still running a hook from a previous lease).
func setExporterNotReady(ctx context.Context, name string, status string) {
	exporter := getExporter(ctx, name)
	meta.SetStatusCondition(&exporter.Status.Conditions, metav1.Condition{
		Type:   string(jumpstarterdevv1alpha1.ExporterConditionTypeRegistered),
		Status: metav1.ConditionTrue,
		Reason: "dummy",
	})
	meta.SetStatusCondition(&exporter.Status.Conditions, metav1.Condition{
		Type:   string(jumpstarterdevv1alpha1.ExporterConditionTypeOnline),
		Status: metav1.ConditionTrue,
		Reason: "dummy",
	})
	exporter.Status.Devices = []jumpstarterdevv1alpha1.Device{{}}
	exporter.Status.LastSeen = metav1.Now()
	exporter.Status.ExporterStatusValue = status
	exporter.Status.StatusMessage = "Running hook"
	Expect(k8sClient.Status().Update(ctx, exporter)).To(Succeed())
}

// setExporterLeaseHooks sets an exporter as online, registered and reporting
// Available (as a status sent before its record changed can still read), whether
// it records its lease hooks, and a lease hook record for an earlier lease whose
// beforeLease hook succeeded and whose afterLease hook is in the given state
// (nil: not started).
func setExporterLeaseHooks(
	ctx context.Context, name string, records bool, afterLease *jumpstarterdevv1alpha1.LeaseHookStatus,
) {
	setExporterNotReady(ctx, name, jumpstarterdevv1alpha1.ExporterStatusAvailable)
	exporter := getExporter(ctx, name)
	exporter.Status.RecordsLeaseHooks = records
	exporter.Status.LeaseHooks = &jumpstarterdevv1alpha1.ExporterLeaseHooks{
		LeaseRef: corev1.LocalObjectReference{Name: "previous-lease"},
		LeaseUID: "previous-lease-uid",
		BeforeLease: &jumpstarterdevv1alpha1.LeaseHookStatus{
			Phase: jumpstarterdevv1alpha1.LeaseHookPhaseSucceeded, LastTransitionTime: metav1.Now(),
		},
		AfterLease: afterLease,
	}
	Expect(k8sClient.Status().Update(ctx, exporter)).To(Succeed())
}

func reconcileLease(ctx context.Context, lease *jumpstarterdevv1alpha1.Lease) reconcile.Result {

	// reconcile the exporters
	typeNamespacedName := types.NamespacedName{
		Name:      lease.Name,
		Namespace: "default",
	}

	leaseReconciler := &LeaseReconciler{
		Client:    k8sClient,
		APIReader: k8sClient,
		Scheme:    k8sClient.Scheme(),
	}

	signer, err := oidc.NewSignerFromSeed([]byte{}, "https://example.com", "dummy")
	Expect(err).NotTo(HaveOccurred())

	exporterReconciler := &ExporterReconciler{
		Client: k8sClient,
		Scheme: k8sClient.Scheme(),
		Signer: signer,
	}

	res, err := leaseReconciler.Reconcile(ctx, reconcile.Request{
		NamespacedName: typeNamespacedName,
	})
	Expect(err).NotTo(HaveOccurred())

	for _, owner := range getLease(ctx, lease.Name).OwnerReferences {
		_, err := exporterReconciler.Reconcile(ctx, reconcile.Request{
			NamespacedName: types.NamespacedName{Namespace: lease.Namespace, Name: owner.Name},
		})
		Expect(err).NotTo(HaveOccurred())
	}

	return res
}

func getLease(ctx context.Context, name string) *jumpstarterdevv1alpha1.Lease {
	lease := &jumpstarterdevv1alpha1.Lease{}
	err := k8sClient.Get(ctx, types.NamespacedName{
		Name:      name,
		Namespace: "default",
	}, lease)
	Expect(err).NotTo(HaveOccurred())
	return lease
}

func getExporter(ctx context.Context, name string) *jumpstarterdevv1alpha1.Exporter {
	exporter := &jumpstarterdevv1alpha1.Exporter{}
	err := k8sClient.Get(ctx, types.NamespacedName{
		Name:      name,
		Namespace: "default",
	}, exporter)
	Expect(err).NotTo(HaveOccurred())
	return exporter
}

func deleteLeases(ctx context.Context, leases ...string) {
	for _, lease := range leases {
		leaseObj := &jumpstarterdevv1alpha1.Lease{
			ObjectMeta: metav1.ObjectMeta{
				Name:      lease,
				Namespace: "default",
			},
		}
		_ = k8sClient.Delete(ctx, leaseObj)
	}
}

// Pending leases with offline exporters requeue every 1 second with no backoff.
// With MaxConcurrentReconciles=1 (default), N stuck leases generate N reconcile
// cycles per second, starving new lease requests from being processed promptly.
var _ = Describe("Pending lease queue starvation", func() {
	const (
		starveLease1 = "starve-pending-1"
		starveLease2 = "starve-pending-2"
		starveLease3 = "starve-pending-3"
		starveLease4 = "starve-pending-4"
		starveLease5 = "starve-pending-5"
	)

	BeforeEach(func() {
		createExporters(context.Background(), testExporter1DutA, testExporter2DutA, testExporter3DutB)
	})
	AfterEach(func() {
		ctx := context.Background()
		deleteExporters(ctx, testExporter1DutA, testExporter2DutA, testExporter3DutB)
		deleteLeases(ctx,
			starveLease1, starveLease2, starveLease3, starveLease4, starveLease5,
		)
	})

	When("multiple leases are pending because all exporters are offline", func() {
		It("should use exponential backoff instead of fixed 1-second requeue", func() {
			ctx := context.Background()

			// All exporters offline
			setExporterOnlineConditions(ctx, testExporter1DutA.Name, metav1.ConditionFalse)
			setExporterOnlineConditions(ctx, testExporter2DutA.Name, metav1.ConditionFalse)
			setExporterOnlineConditions(ctx, testExporter3DutB.Name, metav1.ConditionFalse)

			pendingNames := []string{starveLease1, starveLease2, starveLease3, starveLease4, starveLease5}
			for _, name := range pendingNames {
				lease := leaseDutA2Sec.DeepCopy()
				lease.Name = name
				Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			}

			leaseReconciler := &LeaseReconciler{
				Client:    k8sClient,
				APIReader: k8sClient,
				Scheme:    k8sClient.Scheme(),
			}

			// First reconcile sets the Pending condition with LastTransitionTime=now
			for _, name := range pendingNames {
				_, err := leaseReconciler.Reconcile(ctx, reconcile.Request{
					NamespacedName: types.NamespacedName{Name: name, Namespace: "default"},
				})
				Expect(err).NotTo(HaveOccurred())
			}

			// Simulate time passing: patch LastTransitionTime on the Pending
			// condition to 60 seconds ago. In production this happens naturally
			// as the lease sits pending; in tests we fast-forward the clock.
			pastTime := metav1.NewTime(time.Now().Add(-60 * time.Second))
			for _, name := range pendingNames {
				lease := getLease(ctx, name)
				for i := range lease.Status.Conditions {
					if lease.Status.Conditions[i].Type == string(jumpstarterdevv1alpha1.LeaseConditionTypePending) {
						lease.Status.Conditions[i].LastTransitionTime = pastTime
					}
				}
				Expect(k8sClient.Status().Update(ctx, lease)).To(Succeed())
			}

			// Now reconcile again — backoff should be well above 1 second
			for _, name := range pendingNames {
				result, err := leaseReconciler.Reconcile(ctx, reconcile.Request{
					NamespacedName: types.NamespacedName{Name: name, Namespace: "default"},
				})
				Expect(err).NotTo(HaveOccurred())
				Expect(result.RequeueAfter).To(BeNumerically(">", time.Second),
					"lease %s should back off beyond 1s after being pending for 60s", name)
				Expect(result.RequeueAfter).To(BeNumerically("<=", maxPendingRequeue),
					"lease %s backoff should not exceed the cap", name)
			}
		})
	})

	When("a pending lease is reconciled again and nothing has changed", func() {
		It("should not write the lease, even when the exporters are listed in another order", func() {
			ctx := context.Background()
			setExporterOnlineConditions(ctx, testExporter1DutA.Name, metav1.ConditionFalse)
			setExporterOnlineConditions(ctx, testExporter2DutA.Name, metav1.ConditionFalse)

			lease := leaseDutA2Sec.DeepCopy()
			lease.Name = starveLease1
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())

			countingClient, writes := newWriteCountingClient()
			lists := &reversibleLists{Client: countingClient}
			leaseReconciler := &LeaseReconciler{Client: lists, APIReader: k8sClient, Scheme: k8sClient.Scheme()}
			request := reconcile.Request{NamespacedName: types.NamespacedName{Name: lease.Name, Namespace: "default"}}

			_, err := leaseReconciler.Reconcile(ctx, request)
			Expect(err).NotTo(HaveOccurred())
			Expect(*writes).NotTo(BeZero(), "the first reconcile marks the lease pending")
			Expect(meta.IsStatusConditionTrue(getLease(ctx, lease.Name).Status.Conditions,
				string(jumpstarterdevv1alpha1.LeaseConditionTypePending))).To(BeTrue())

			*writes = 0
			lists.reversed = true
			_, err = leaseReconciler.Reconcile(ctx, request)
			Expect(err).NotTo(HaveOccurred())
			Expect(*writes).To(BeZero())
		})
	})
})

// reversibleLists serves every list in reverse once reversed is set. The test
// API server lists objects by name, but the manager's cache lists them in no
// particular order, and can list them in another on the next read.
type reversibleLists struct {
	client.Client
	reversed bool
}

func (c *reversibleLists) List(ctx context.Context, list client.ObjectList, opts ...client.ListOption) error {
	if err := c.Client.List(ctx, list, opts...); err != nil || !c.reversed {
		return err
	}
	items, err := meta.ExtractList(list)
	if err != nil {
		return err
	}
	slices.Reverse(items)
	return meta.SetList(list, items)
}

// laggingLeaseCache serves lease lists from a snapshot taken earlier, the way
// the manager's cache can still miss a status write that has succeeded. The
// snapshot holds the leases of one namespace.
type laggingLeaseCache struct {
	client.Client
	snapshot jumpstarterdevv1alpha1.LeaseList
}

func (c *laggingLeaseCache) List(ctx context.Context, list client.ObjectList, opts ...client.ListOption) error {
	leases, ok := list.(*jumpstarterdevv1alpha1.LeaseList)
	if !ok {
		return c.Client.List(ctx, list, opts...)
	}
	listOpts := (&client.ListOptions{}).ApplyOptions(opts)
	leases.Items = nil
	for _, lease := range c.snapshot.Items {
		if listOpts.LabelSelector.Matches(labels.Set(lease.Labels)) {
			leases.Items = append(leases.Items, *lease.DeepCopy())
		}
	}
	return nil
}

// Each lease here is reconciled after the previous one was assigned an
// exporter, while the cache still shows none of them assigned.
var _ = Describe("Lease assignment with a lagging cache", func() {
	leaseNames := []string{lease1Name, lease2Name, lease3Name}

	BeforeEach(func() {
		ctx := context.Background()
		createExporters(ctx, testExporter1DutA, testExporter2DutA)
		setExporterOnlineConditions(ctx, testExporter1DutA.Name, metav1.ConditionTrue)
		setExporterOnlineConditions(ctx, testExporter2DutA.Name, metav1.ConditionTrue)
	})
	AfterEach(func() {
		ctx := context.Background()
		deleteExporters(ctx, testExporter1DutA, testExporter2DutA)
		deleteLeases(ctx, leaseNames...)
	})

	It("should not assign an exporter to two leases", func() {
		ctx := context.Background()
		for _, name := range leaseNames {
			lease := leaseDutA2Sec.DeepCopy()
			lease.Name = name
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
		}

		cache := &laggingLeaseCache{Client: k8sClient}
		Expect(k8sClient.List(ctx, &cache.snapshot, client.InNamespace("default"))).To(Succeed())
		leaseReconciler := &LeaseReconciler{
			Client:    cache,
			APIReader: k8sClient,
			Scheme:    k8sClient.Scheme(),
		}
		for _, name := range leaseNames {
			_, err := leaseReconciler.Reconcile(ctx, reconcile.Request{
				NamespacedName: types.NamespacedName{Name: name, Namespace: "default"},
			})
			Expect(err).NotTo(HaveOccurred())
		}

		leasesByExporter := map[string][]string{}
		for _, name := range leaseNames {
			if ref := getLease(ctx, name).Status.ExporterRef; ref != nil {
				leasesByExporter[ref.Name] = append(leasesByExporter[ref.Name], name)
			}
		}
		Expect(leasesByExporter).To(HaveEach(HaveLen(1)), "an exporter is assigned to more than one lease")
		Expect(leasesByExporter).To(HaveLen(2), "both exporters should be assigned")
	})
})

var _ = Describe("orderApprovedExporters", func() {
	When("some approved exporters are accessible in spot mode", func() {
		It("should put them last", func() {
			approvedExporters := []ApprovedExporter{
				{
					Policy:        jumpstarterdevv1alpha1.Policy{Priority: 0, SpotAccess: true},
					Exporter:      *testExporter1DutA,
					ExistingLease: &jumpstarterdevv1alpha1.Lease{},
				},
				{
					Policy:        jumpstarterdevv1alpha1.Policy{Priority: 0, SpotAccess: false},
					Exporter:      *testExporter2DutA,
					ExistingLease: &jumpstarterdevv1alpha1.Lease{},
				},
			}
			ordered := orderApprovedExporters(approvedExporters)
			Expect(ordered[0].Exporter.Name).To(Equal(testExporter2DutA.Name))
			Expect(ordered[0].Policy.SpotAccess).To(BeFalse())
			Expect(ordered[1].Exporter.Name).To(Equal(testExporter1DutA.Name))
			Expect(ordered[1].Policy.SpotAccess).To(BeTrue())
		})
	})

	When("mixed priorities, spot access, lease status are in the list", func() {
		It("should order them properly", func() {
			approvedExporters := []ApprovedExporter{
				{
					Policy:   jumpstarterdevv1alpha1.Policy{Priority: 5, SpotAccess: false},
					Exporter: *testExporter2DutA,
				},
				{
					Policy:        jumpstarterdevv1alpha1.Policy{Priority: 100, SpotAccess: true},
					Exporter:      *testExporter2DutA,
					ExistingLease: &jumpstarterdevv1alpha1.Lease{},
				},
				{
					Policy:   jumpstarterdevv1alpha1.Policy{Priority: 10, SpotAccess: false},
					Exporter: *testExporter1DutA,
				},
				{
					Policy:   jumpstarterdevv1alpha1.Policy{Priority: 5, SpotAccess: false},
					Exporter: *testExporter1DutA,
				},
				{
					Policy:   jumpstarterdevv1alpha1.Policy{Priority: 10, SpotAccess: true},
					Exporter: *testExporter2DutA,
				},
			}

			ordered := orderApprovedExporters(approvedExporters)
			Expect(ordered[0].Policy.Priority).To(Equal(int(10)))
			Expect(ordered[0].Policy.SpotAccess).To(BeFalse())
			Expect(ordered[0].Exporter.Name).To(Equal(testExporter1DutA.Name))

			Expect(ordered[1].Policy.Priority).To(Equal(int(5)))
			Expect(ordered[1].Policy.SpotAccess).To(BeFalse())
			Expect(ordered[1].Exporter.Name).To(Equal(testExporter1DutA.Name))

			Expect(ordered[2].Policy.Priority).To(Equal(int(5)))
			Expect(ordered[2].Policy.SpotAccess).To(BeFalse())
			Expect(ordered[2].Exporter.Name).To(Equal(testExporter2DutA.Name))

			Expect(ordered[3].Policy.Priority).To(Equal(int(10)))
			Expect(ordered[3].Policy.SpotAccess).To(BeTrue())
			Expect(ordered[3].Exporter.Name).To(Equal(testExporter2DutA.Name))

			Expect(ordered[4].Policy.Priority).To(Equal(int(100)))
			Expect(ordered[4].Policy.SpotAccess).To(BeTrue())
			Expect(ordered[4].Exporter.Name).To(Equal(testExporter2DutA.Name))

		})
	})
})

var _ = Describe("eligibleExporters", func() {
	When("candidates are equally ranked", func() {
		It("should return each distinct exporter exactly once", func() {
			candidates := []ApprovedExporter{
				{Policy: jumpstarterdevv1alpha1.Policy{Priority: 10}, Exporter: *testExporter1DutA},
				{Policy: jumpstarterdevv1alpha1.Policy{Priority: 10}, Exporter: *testExporter2DutA},
				// the same exporter approved by a second policy rule must not
				// get a bigger share of the random draw
				{Policy: jumpstarterdevv1alpha1.Policy{Priority: 10}, Exporter: *testExporter1DutA},
			}
			eligible := eligibleExporters(orderApprovedExporters(candidates))
			Expect(eligible).To(HaveLen(2))
			names := []string{eligible[0].Exporter.Name, eligible[1].Exporter.Name}
			Expect(names).To(ConsistOf(testExporter1DutA.Name, testExporter2DutA.Name))
		})
	})

	When("candidates are ranked differently", func() {
		It("should only keep the best ranked group", func() {
			candidates := []ApprovedExporter{
				{Policy: jumpstarterdevv1alpha1.Policy{Priority: 10}, Exporter: *testExporter1DutA},
				{Policy: jumpstarterdevv1alpha1.Policy{Priority: 10}, Exporter: *testExporter2DutA},
				{Policy: jumpstarterdevv1alpha1.Policy{Priority: 5}, Exporter: *testExporter3DutB},
				{Policy: jumpstarterdevv1alpha1.Policy{Priority: 100, SpotAccess: true}, Exporter: *testExporter2DutA},
			}
			eligible := eligibleExporters(orderApprovedExporters(candidates))
			Expect(eligible).To(HaveLen(2))
			names := []string{eligible[0].Exporter.Name, eligible[1].Exporter.Name}
			Expect(names).To(ConsistOf(testExporter1DutA.Name, testExporter2DutA.Name))
			for _, e := range eligible {
				Expect(e.Policy.Priority).To(Equal(10))
				Expect(e.Policy.SpotAccess).To(BeFalse())
			}
		})
	})

	When("there are no candidates", func() {
		It("should return none", func() {
			Expect(eligibleExporters(nil)).To(BeEmpty())
		})
	})
})

var _ = Describe("filterOutDisabledExporters", func() {
	boolTrue := true
	boolFalse := false

	It("should keep exporters with nil Enabled (backward compat)", func() {
		exporters := []jumpstarterdevv1alpha1.Exporter{
			{ObjectMeta: metav1.ObjectMeta{Name: "nil-enabled"}},
		}
		result := filterOutDisabledExporters(exporters, false)
		Expect(result).To(HaveLen(1))
		Expect(result[0].Name).To(Equal("nil-enabled"))
	})

	It("should keep exporters with Enabled=true", func() {
		exporters := []jumpstarterdevv1alpha1.Exporter{
			{
				ObjectMeta: metav1.ObjectMeta{Name: "enabled"},
				Spec:       jumpstarterdevv1alpha1.ExporterSpec{Enabled: &boolTrue},
			},
		}
		result := filterOutDisabledExporters(exporters, false)
		Expect(result).To(HaveLen(1))
		Expect(result[0].Name).To(Equal("enabled"))
	})

	It("should remove exporters with Enabled=false", func() {
		exporters := []jumpstarterdevv1alpha1.Exporter{
			{
				ObjectMeta: metav1.ObjectMeta{Name: "disabled"},
				Spec:       jumpstarterdevv1alpha1.ExporterSpec{Enabled: &boolFalse},
			},
		}
		result := filterOutDisabledExporters(exporters, false)
		Expect(result).To(BeEmpty())
	})

	It("should keep disabled exporters when allowDisabled is true", func() {
		exporters := []jumpstarterdevv1alpha1.Exporter{
			{
				ObjectMeta: metav1.ObjectMeta{Name: "disabled"},
				Spec:       jumpstarterdevv1alpha1.ExporterSpec{Enabled: &boolFalse},
			},
		}
		result := filterOutDisabledExporters(exporters, true)
		Expect(result).To(HaveLen(1))
		Expect(result[0].Name).To(Equal("disabled"))
	})

	It("should filter correctly with a mix of nil, true, and false", func() {
		exporters := []jumpstarterdevv1alpha1.Exporter{
			{ObjectMeta: metav1.ObjectMeta{Name: "nil-enabled"}},
			{
				ObjectMeta: metav1.ObjectMeta{Name: "enabled"},
				Spec:       jumpstarterdevv1alpha1.ExporterSpec{Enabled: &boolTrue},
			},
			{
				ObjectMeta: metav1.ObjectMeta{Name: "disabled"},
				Spec:       jumpstarterdevv1alpha1.ExporterSpec{Enabled: &boolFalse},
			},
			{
				ObjectMeta: metav1.ObjectMeta{Name: "also-disabled"},
				Spec:       jumpstarterdevv1alpha1.ExporterSpec{Enabled: &boolFalse},
			},
		}
		result := filterOutDisabledExporters(exporters, false)
		Expect(result).To(HaveLen(2))
		Expect(result[0].Name).To(Equal("nil-enabled"))
		Expect(result[1].Name).To(Equal("enabled"))
	})

	It("should not modify the original slice", func() {
		exporters := []jumpstarterdevv1alpha1.Exporter{
			{ObjectMeta: metav1.ObjectMeta{Name: "enabled"}},
			{
				ObjectMeta: metav1.ObjectMeta{Name: "disabled"},
				Spec:       jumpstarterdevv1alpha1.ExporterSpec{Enabled: &boolFalse},
			},
		}
		result := filterOutDisabledExporters(exporters, false)
		Expect(result).To(HaveLen(1))
		Expect(exporters).To(HaveLen(2)) // original unchanged
	})
})

var _ = Describe("skipEndedPredicate", func() {
	var skipEnded predicate.Funcs

	BeforeEach(func() {
		skipEnded = skipEndedPredicate()
	})

	It("should admit creates for non-ended leases", func() {
		lease := &jumpstarterdevv1alpha1.Lease{}
		Expect(skipEnded.Create(event.CreateEvent{Object: lease})).To(BeTrue())
	})

	It("should reject creates for ended leases", func() {
		lease := &jumpstarterdevv1alpha1.Lease{
			ObjectMeta: metav1.ObjectMeta{
				Labels: map[string]string{
					string(jumpstarterdevv1alpha1.LeaseLabelEnded): jumpstarterdevv1alpha1.LeaseLabelEndedValue,
				},
			},
		}
		Expect(skipEnded.Create(event.CreateEvent{Object: lease})).To(BeFalse())
	})

	It("should reject updates where new object has ended label", func() {
		oldLease := &jumpstarterdevv1alpha1.Lease{}
		newLease := &jumpstarterdevv1alpha1.Lease{
			ObjectMeta: metav1.ObjectMeta{
				Labels: map[string]string{
					string(jumpstarterdevv1alpha1.LeaseLabelEnded): jumpstarterdevv1alpha1.LeaseLabelEndedValue,
				},
			},
		}
		Expect(skipEnded.Update(event.UpdateEvent{ObjectOld: oldLease, ObjectNew: newLease})).To(BeFalse())
	})

	It("should admit updates for non-ended leases", func() {
		oldLease := &jumpstarterdevv1alpha1.Lease{}
		newLease := &jumpstarterdevv1alpha1.Lease{}
		Expect(skipEnded.Update(event.UpdateEvent{ObjectOld: oldLease, ObjectNew: newLease})).To(BeTrue())
	})

	It("should admit updates for ended-in-status but unlabeled leases so label can be backfilled", func() {
		oldLease := &jumpstarterdevv1alpha1.Lease{}
		newLease := &jumpstarterdevv1alpha1.Lease{
			Status: jumpstarterdevv1alpha1.LeaseStatus{
				Ended: true,
			},
		}
		// No ended label → predicate admits → reconciler runs → backfills label
		Expect(skipEnded.Update(event.UpdateEvent{ObjectOld: oldLease, ObjectNew: newLease})).To(BeTrue())
	})

	It("should always admit deletes", func() {
		lease := &jumpstarterdevv1alpha1.Lease{
			ObjectMeta: metav1.ObjectMeta{
				Labels: map[string]string{
					string(jumpstarterdevv1alpha1.LeaseLabelEnded): jumpstarterdevv1alpha1.LeaseLabelEndedValue,
				},
			},
		}
		Expect(skipEnded.Delete(event.DeleteEvent{Object: lease})).To(BeTrue())
	})

})

var _ = Describe("Scheduled Leases", func() {
	BeforeEach(func() {
		createExporters(context.Background(), testExporter1DutA, testExporter2DutA, testExporter3DutB)
		setExporterOnlineConditions(context.Background(), testExporter1DutA.Name, metav1.ConditionTrue)
		setExporterOnlineConditions(context.Background(), testExporter2DutA.Name, metav1.ConditionTrue)
		setExporterOnlineConditions(context.Background(), testExporter3DutB.Name, metav1.ConditionTrue)
	})
	AfterEach(func() {
		ctx := context.Background()
		deleteExporters(ctx, testExporter1DutA, testExporter2DutA, testExporter3DutB)
		deleteLeases(ctx, lease1Name, lease2Name, lease3Name)
	})

	When("creating lease with Duration only (immediate lease)", func() {
		It("should acquire exporter immediately and set effective begin time", func() {
			lease := leaseDutA2Sec.DeepCopy()
			lease.Spec.Duration = &metav1.Duration{Duration: 2 * time.Second}
			lease.Spec.BeginTime = nil
			lease.Spec.EndTime = nil

			ctx := context.Background()
			beforeCreate := time.Now().Truncate(time.Second)
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)
			afterReconcile := time.Now().Truncate(time.Second)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Spec.BeginTime).To(BeNil(), "Spec.BeginTime should remain nil for immediate leases")
			Expect(updatedLease.Spec.EndTime).To(BeNil(), "Spec.EndTime should remain nil")
			Expect(updatedLease.Status.BeginTime).NotTo(BeNil(), "Status.BeginTime should be set")
			Expect(updatedLease.Status.BeginTime.Time).To(BeTemporally(">=", beforeCreate))
			Expect(updatedLease.Status.BeginTime.Time).To(BeTemporally("<=", afterReconcile))
			Expect(updatedLease.Status.ExporterRef).NotTo(BeNil(), "Should have acquired exporter immediately")
		})
	})

	When("creating lease with BeginTime + Duration (scheduled lease)", func() {
		It("should wait until BeginTime before acquiring exporter", func() {
			lease := leaseDutA2Sec.DeepCopy()
			futureTime := metav1.NewTime(time.Now().Add(2 * time.Second).Truncate(time.Second))
			lease.Spec.BeginTime = &futureTime
			lease.Spec.Duration = &metav1.Duration{Duration: 1 * time.Second}
			lease.Spec.EndTime = nil

			ctx := context.Background()
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			result := reconcileLease(ctx, lease)

			// Should requeue for future time
			Expect(result.RequeueAfter).To(BeNumerically(">", 0))
			Expect(result.RequeueAfter).To(BeNumerically("<=", 2*time.Second))

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).To(BeNil(), "Should not have acquired exporter yet")
			Expect(updatedLease.Status.BeginTime).To(BeNil(), "Status.BeginTime should not be set yet")

			// Poll until BeginTime passes and exporter is acquired
			Eventually(func() bool {
				_ = reconcileLease(ctx, lease)
				updatedLease = getLease(ctx, lease.Name)
				return updatedLease.Status.ExporterRef != nil
			}).WithTimeout(3*time.Second).WithPolling(50*time.Millisecond).Should(BeTrue(), "Should have acquired exporter after BeginTime")

			Expect(updatedLease.Status.BeginTime).NotTo(BeNil(), "Status.BeginTime should be set")
			Expect(updatedLease.Status.BeginTime.Time).To(BeTemporally(">=", futureTime.Time))
		})
	})

	When("creating a lease whose BeginTime is already in the past", func() {
		It("should use the acquisition time as the effective begin time", func() {
			lease := leaseDutA2Sec.DeepCopy()
			pastBeginTime := time.Now().Truncate(time.Second).Add(-10 * time.Second)
			futureEndTime := time.Now().Truncate(time.Second).Add(20 * time.Second)

			lease.Spec.BeginTime = &metav1.Time{Time: pastBeginTime}
			lease.Spec.EndTime = &metav1.Time{Time: futureEndTime}
			lease.Spec.Duration = &metav1.Duration{Duration: futureEndTime.Sub(pastBeginTime)}

			ctx := context.Background()
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())

			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).NotTo(BeNil(), "Should acquire exporter immediately")
			Expect(updatedLease.Status.BeginTime).NotTo(BeNil(), "Status.BeginTime should be set")

			// Status.BeginTime should be the actual acquisition time (now), not Spec.BeginTime
			// Allow generous tolerance for CI environments with second-precision timestamps
			now := time.Now().Truncate(time.Second)
			Expect(updatedLease.Status.BeginTime.Time).To(BeTemporally(">=", now.Add(-2*time.Second)))
			Expect(updatedLease.Status.BeginTime.Time).To(BeTemporally("<=", now.Add(2*time.Second)))

			// EffectiveDuration should be based on actual Status.BeginTime, not Spec.BeginTime
			// Since timestamps have second precision, allow up to 1 second tolerance
			pbLease := updatedLease.ToProtobuf()
			Expect(pbLease.EffectiveDuration).NotTo(BeNil())
			actualDuration := pbLease.EffectiveDuration.AsDuration()
			// Should be small (just acquired), allowing for second-precision truncation
			Expect(actualDuration).To(BeNumerically("<=", 2*time.Second))
			Expect(actualDuration).To(BeNumerically(">=", 0))
		})
	})

	When("creating a scheduled lease whose whole window is already in the past", func() {
		It("should end on the first reconcile", func() {
			lease := leaseDutA2Sec.DeepCopy()
			// BeginTime + Duration is already behind us
			pastBeginTime := metav1.NewTime(time.Now().Truncate(time.Second).Add(-2 * time.Second))
			lease.Spec.BeginTime = &pastBeginTime
			lease.Spec.Duration = &metav1.Duration{Duration: 1 * time.Second}

			ctx := context.Background()
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			result := reconcileLease(ctx, lease)
			Expect(result.RequeueAfter).To(BeZero())

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.Ended).To(BeTrue())
			Expect(updatedLease.Status.EndTime).NotTo(BeNil())
		})
	})

	// RequeueAfter on an acquired lease is the computed expiry deadline, so asserting
	// it pins which time fields win without waiting for the lease to end.
	DescribeTable("expiry deadline of an acquired lease",
		func(begin, end, duration *time.Duration, expected time.Duration) {
			now := time.Now().Truncate(time.Second)
			lease := leaseDutA2Sec.DeepCopy()
			lease.Spec.Duration = nil
			if begin != nil {
				lease.Spec.BeginTime = &metav1.Time{Time: now.Add(*begin)}
			}
			if end != nil {
				lease.Spec.EndTime = &metav1.Time{Time: now.Add(*end)}
			}
			if duration != nil {
				lease.Spec.Duration = &metav1.Duration{Duration: *duration}
			}

			ctx := context.Background()
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			result := reconcileLease(ctx, lease)
			elapsed := time.Since(now)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).NotTo(BeNil())
			Expect(updatedLease.Status.Ended).To(BeFalse())
			// Deadlines are anchored at or after now, and the reconcile computes
			// RequeueAfter later still, so it can only fall short of expected, by at
			// most the time elapsed since now.
			Expect(result.RequeueAfter).To(And(
				BeNumerically("<=", expected),
				BeNumerically(">=", expected-elapsed),
			))
		},
		Entry("Duration only expires at Status.BeginTime + Duration",
			nil, nil, new(30*time.Second), 30*time.Second),
		Entry("BeginTime + Duration expires at Spec.BeginTime + Duration, not acquisition + Duration",
			new(-10*time.Second), nil, new(30*time.Second), 20*time.Second),
		Entry("EndTime only expires at EndTime",
			nil, new(10*time.Second), nil, 10*time.Second),
		Entry("EndTime wins over Status.BeginTime + Duration",
			nil, new(10*time.Second), new(30*time.Second), 10*time.Second),
		Entry("EndTime wins over Spec.BeginTime + Duration",
			new(-10*time.Second), new(10*time.Second), new(30*time.Second), 10*time.Second),
	)

	When("checking EffectiveDuration on active lease", func() {
		It("should calculate EffectiveDuration as current time minus Status.BeginTime", func() {
			lease := leaseDutA2Sec.DeepCopy()
			lease.Spec.Duration = &metav1.Duration{Duration: 10 * time.Second} // Long duration so it doesn't expire

			ctx := context.Background()
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).NotTo(BeNil())
			Expect(updatedLease.Status.BeginTime).NotTo(BeNil())
			Expect(updatedLease.Status.EndTime).To(BeNil(), "Active lease should not have EndTime")

			// Check EffectiveDuration on active lease
			beforeCheck := time.Now().Truncate(time.Second)
			pbLease := updatedLease.ToProtobuf()
			afterCheck := time.Now().Truncate(time.Second).Add(time.Second)

			Expect(pbLease.EffectiveBeginTime).NotTo(BeNil())
			Expect(pbLease.EffectiveEndTime).To(BeNil(), "Active lease should not have EffectiveEndTime")
			Expect(pbLease.EffectiveDuration).NotTo(BeNil())

			// EffectiveDuration should be approximately now() - BeginTime
			expectedMinDuration := beforeCheck.Sub(updatedLease.Status.BeginTime.Time)
			expectedMaxDuration := afterCheck.Sub(updatedLease.Status.BeginTime.Time)
			actualDuration := pbLease.EffectiveDuration.AsDuration()
			Expect(actualDuration).To(BeNumerically(">=", expectedMinDuration))
			Expect(actualDuration).To(BeNumerically("<=", expectedMaxDuration))
		})
	})

	When("multiple leases with different BeginTimes", func() {
		It("should acquire exporters at their respective BeginTimes", func() {
			ctx := context.Background()

			// Immediate lease
			lease1 := leaseDutA2Sec.DeepCopy()
			lease1.Name = lease1Name
			lease1.Spec.Duration = &metav1.Duration{Duration: 5 * time.Second}
			Expect(k8sClient.Create(ctx, lease1)).To(Succeed())
			_ = reconcileLease(ctx, lease1)

			updatedLease1 := getLease(ctx, lease1Name)
			Expect(updatedLease1.Status.ExporterRef).NotTo(BeNil())
			exporter1 := updatedLease1.Status.ExporterRef.Name

			// Scheduled lease 2s in future
			lease2 := leaseDutA2Sec.DeepCopy()
			lease2.Name = lease2Name
			futureTime := metav1.NewTime(time.Now().Truncate(time.Second).Add(2 * time.Second))
			lease2.Spec.BeginTime = &futureTime
			lease2.Spec.Duration = &metav1.Duration{Duration: 1 * time.Second}
			Expect(k8sClient.Create(ctx, lease2)).To(Succeed())
			_ = reconcileLease(ctx, lease2)

			updatedLease2 := getLease(ctx, lease2Name)
			Expect(updatedLease2.Status.ExporterRef).To(BeNil(), "Scheduled lease should wait")

			// Poll until lease2's BeginTime passes and exporter is acquired
			Eventually(func() bool {
				_ = reconcileLease(ctx, lease2)
				updatedLease2 = getLease(ctx, lease2Name)
				return updatedLease2.Status.ExporterRef != nil
			}).WithTimeout(2200*time.Millisecond).WithPolling(50*time.Millisecond).Should(BeTrue(), "Should acquire after BeginTime")
			exporter2 := updatedLease2.Status.ExporterRef.Name

			// Should have acquired different exporters (both dut:a exporters)
			Expect(exporter2).NotTo(Equal(exporter1))
			Expect([]string{exporter1, exporter2}).To(ConsistOf(testExporter1DutA.Name, testExporter2DutA.Name))
		})
	})

	// EndTime in the past
	When("creating lease with EndTime already in the past", func() {
		It("should create but expire immediately", func() {
			lease := leaseDutA2Sec.DeepCopy()
			pastEndTime := metav1.NewTime(time.Now().Truncate(time.Second).Add(-500 * time.Millisecond))
			lease.Spec.EndTime = &pastEndTime
			lease.Spec.Duration = nil

			ctx := context.Background()
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			// Should acquire exporter (or try to)
			// Then immediately expire because EndTime is in the past
			Expect(updatedLease.Status.Ended).To(BeTrue(), "Lease should be ended immediately")
			Expect(updatedLease.Status.EndTime).NotTo(BeNil())
		})
	})

	// Early release scenarios
	When("releasing a scheduled lease before it starts", func() {
		It("should cancel the scheduled lease", func() {
			lease := leaseDutA2Sec.DeepCopy()
			// Far enough ahead that BeginTime cannot arrive during the test
			futureTime := metav1.NewTime(time.Now().Add(time.Hour))
			lease.Spec.BeginTime = &futureTime
			lease.Spec.Duration = &metav1.Duration{Duration: time.Hour}

			ctx := context.Background()
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).To(BeNil(), "Should not have acquired yet")
			Expect(updatedLease.Status.Ended).To(BeFalse())

			// Release before BeginTime
			updatedLease.Spec.Release = true
			Expect(k8sClient.Update(ctx, updatedLease)).To(Succeed())
			_ = reconcileLease(ctx, updatedLease)

			updatedLease = getLease(ctx, lease.Name)
			Expect(updatedLease.Status.Ended).To(BeTrue(), "Should be cancelled/ended")
			Expect(updatedLease.Status.ExporterRef).To(BeNil(), "Should never have acquired exporter")
		})
	})

	When("releasing an active lease early", func() {
		It("should have EffectiveDuration matching actual time held", func() {
			lease := leaseDutA2Sec.DeepCopy()
			lease.Spec.Duration = &metav1.Duration{Duration: 10 * time.Second} // Long duration

			ctx := context.Background()
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).NotTo(BeNil())
			Expect(updatedLease.Status.BeginTime).NotTo(BeNil())
			beginTime := updatedLease.Status.BeginTime.Time

			// Brief wait to ensure some time has passed
			time.Sleep(50 * time.Millisecond)

			// Release early
			updatedLease = getLease(ctx, lease.Name)
			updatedLease.Spec.Release = true
			Expect(k8sClient.Update(ctx, updatedLease)).To(Succeed())
			_ = reconcileLease(ctx, updatedLease)

			updatedLease = getLease(ctx, lease.Name)
			Expect(updatedLease.Status.Ended).To(BeTrue())
			Expect(updatedLease.Status.EndTime).NotTo(BeNil())

			// EffectiveDuration should be actual time held, not 10 seconds
			// Allow generous tolerance for CI environments with second-precision timestamps
			pbLease := updatedLease.ToProtobuf()
			Expect(pbLease.EffectiveDuration).NotTo(BeNil())
			actualDuration := pbLease.EffectiveDuration.AsDuration()
			expectedDuration := updatedLease.Status.EndTime.Sub(beginTime)
			Expect(actualDuration).To(BeNumerically("~", expectedDuration, 1*time.Second))
			Expect(actualDuration).To(BeNumerically("<=", 2*time.Second), "Should be much less than 10s")
		})
	})

	When("an ended lease has the ended label", func() {
		It("should be a no-op on subsequent reconciles", func() {
			lease := leaseDutA2Sec.DeepCopy()
			lease.Spec.Duration = &metav1.Duration{Duration: 100 * time.Millisecond}

			ctx := context.Background()
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			Eventually(func() bool {
				_ = reconcileLease(ctx, lease)
				return getLease(ctx, lease.Name).Status.Ended
			}).WithTimeout(500 * time.Millisecond).WithPolling(50 * time.Millisecond).Should(BeTrue())

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Labels).To(HaveKeyWithValue(
				string(jumpstarterdevv1alpha1.LeaseLabelEnded),
				jumpstarterdevv1alpha1.LeaseLabelEndedValue,
			))

			// Reconciling again should be a no-op
			result := reconcileLease(ctx, lease)
			Expect(result.RequeueAfter).To(BeZero())
		})
	})

	When("an ended lease is missing the ended label", func() {
		It("should backfill the label on the next reconcile", func() {
			lease := leaseDutA2Sec.DeepCopy()
			lease.Spec.Duration = &metav1.Duration{Duration: 100 * time.Millisecond}

			ctx := context.Background()
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			Eventually(func() bool {
				_ = reconcileLease(ctx, lease)
				return getLease(ctx, lease.Name).Status.Ended
			}).WithTimeout(500 * time.Millisecond).WithPolling(50 * time.Millisecond).Should(BeTrue())

			// Simulate split-brain: remove the ended label as if metadata update failed
			updatedLease := getLease(ctx, lease.Name)
			delete(updatedLease.Labels, string(jumpstarterdevv1alpha1.LeaseLabelEnded))
			Expect(k8sClient.Update(ctx, updatedLease)).To(Succeed())

			// Verify label is gone
			updatedLease = getLease(ctx, lease.Name)
			Expect(updatedLease.Labels).NotTo(HaveKey(string(jumpstarterdevv1alpha1.LeaseLabelEnded)))

			// Reconcile should backfill the label
			_ = reconcileLease(ctx, lease)
			updatedLease = getLease(ctx, lease.Name)
			Expect(updatedLease.Labels).To(HaveKeyWithValue(
				string(jumpstarterdevv1alpha1.LeaseLabelEnded),
				jumpstarterdevv1alpha1.LeaseLabelEndedValue,
			))
		})
	})

	When("extending an active lease by updating EndTime", func() {
		It("should move the expiry deadline to the new EndTime", func() {
			now := time.Now().Truncate(time.Second)
			lease := leaseDutA2Sec.DeepCopy()
			endTime := metav1.NewTime(now.Add(time.Hour))
			lease.Spec.EndTime = &endTime
			lease.Spec.Duration = nil

			ctx := context.Background()
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).NotTo(BeNil(), "Should be active")

			newEndTime := metav1.NewTime(now.Add(2 * time.Hour))
			updatedLease.Spec.EndTime = &newEndTime
			Expect(k8sClient.Update(ctx, updatedLease)).To(Succeed())

			result := reconcileLease(ctx, lease)
			elapsed := time.Since(now)

			Expect(getLease(ctx, lease.Name).Status.Ended).To(BeFalse())
			// Same bounds as the expiry table: the deadline follows the updated EndTime
			Expect(result.RequeueAfter).To(And(
				BeNumerically("<=", 2*time.Hour),
				BeNumerically(">=", 2*time.Hour-elapsed),
			))
		})
	})

	When("shortening an active lease by updating Duration", func() {
		It("should shorten the lease duration", func() {
			lease := leaseDutA2Sec.DeepCopy()
			lease.Spec.Duration = &metav1.Duration{Duration: 1 * time.Second}

			ctx := context.Background()
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).NotTo(BeNil(), "Should be active")
			Expect(updatedLease.Status.BeginTime).NotTo(BeNil())

			// Shorten to 200ms total duration
			updatedLease.Spec.Duration = &metav1.Duration{Duration: 200 * time.Millisecond}
			Expect(k8sClient.Update(ctx, updatedLease)).To(Succeed())

			// Poll until lease expires after shortened duration
			Eventually(func() bool {
				_ = reconcileLease(ctx, lease)
				updatedLease = getLease(ctx, lease.Name)
				return updatedLease.Status.Ended
			}).WithTimeout(500*time.Millisecond).WithPolling(50*time.Millisecond).Should(BeTrue(), "Should expire after shortened duration")
		})
	})

	// Additional edge cases
	When("two scheduled leases compete for the same exporter", func() {
		It("should acquire first lease at BeginTime, then second after first is released", func() {
			ctx := context.Background()

			// Give lease1 an earlier BeginTime to ensure deterministic ordering
			// Use a 2 second gap to ensure lease1 acquires exporter before lease2's BeginTime passes
			lease1BeginTime := metav1.NewTime(time.Now().Truncate(time.Second).Add(2 * time.Second))
			lease2BeginTime := metav1.NewTime(time.Now().Truncate(time.Second).Add(4 * time.Second))

			// Both leases target dut:b (only one exporter available)
			lease1 := leaseDutA2Sec.DeepCopy()
			lease1.Name = lease1Name
			lease1.Spec.Selector.MatchLabels["dut"] = "b"
			lease1.Spec.BeginTime = &lease1BeginTime
			lease1.Spec.Duration = &metav1.Duration{Duration: 10 * time.Second} // Long duration, but we'll release early

			lease2 := leaseDutA2Sec.DeepCopy()
			lease2.Name = lease2Name
			lease2.Spec.Selector.MatchLabels["dut"] = "b"
			lease2.Spec.BeginTime = &lease2BeginTime
			lease2.Spec.Duration = &metav1.Duration{Duration: 10 * time.Second}

			Expect(k8sClient.Create(ctx, lease1)).To(Succeed())
			Expect(k8sClient.Create(ctx, lease2)).To(Succeed())

			// Both should be waiting
			_ = reconcileLease(ctx, lease1)
			_ = reconcileLease(ctx, lease2)

			updatedLease1 := getLease(ctx, lease1Name)
			updatedLease2 := getLease(ctx, lease2Name)
			Expect(updatedLease1.Status.ExporterRef).To(BeNil())
			Expect(updatedLease2.Status.ExporterRef).To(BeNil())

			// Poll until lease1's BeginTime passes and it acquires exporter
			Eventually(func() bool {
				_ = reconcileLease(ctx, lease1)
				_ = reconcileLease(ctx, lease2)
				updatedLease1 = getLease(ctx, lease1Name)
				return updatedLease1.Status.ExporterRef != nil
			}).WithTimeout(3*time.Second).WithPolling(50*time.Millisecond).Should(BeTrue(), "lease1 should acquire exporter")

			updatedLease2 = getLease(ctx, lease2Name)
			Expect(updatedLease2.Status.ExporterRef).To(BeNil(), "lease2 should still be waiting")

			// Explicitly release lease1
			updatedLease1 = getLease(ctx, lease1Name)
			updatedLease1.Spec.Release = true
			Expect(k8sClient.Update(ctx, updatedLease1)).To(Succeed())

			// Poll until lease1 is released and lease2 acquires exporter
			// lease2's BeginTime is at T+4s, so we need enough time to wait for it
			Eventually(func() bool {
				_ = reconcileLease(ctx, lease1)
				_ = reconcileLease(ctx, lease2)
				updatedLease1 = getLease(ctx, lease1Name)
				updatedLease2 = getLease(ctx, lease2Name)
				return updatedLease1.Status.Ended && updatedLease2.Status.ExporterRef != nil
			}).WithTimeout(4*time.Second).WithPolling(50*time.Millisecond).Should(BeTrue(), "lease1 should be released and lease2 should acquire exporter after its BeginTime")
		})
	})

	When("updating scheduled lease to make BeginTime in the past", func() {
		It("should start immediately after update", func() {
			lease := leaseDutA2Sec.DeepCopy()
			futureTime := metav1.NewTime(time.Now().Truncate(time.Second).Add(5 * time.Second))
			lease.Spec.BeginTime = &futureTime
			lease.Spec.Duration = &metav1.Duration{Duration: 1 * time.Second}

			ctx := context.Background()
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updatedLease := getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).To(BeNil(), "Should not have started yet")

			// Update BeginTime to be in the past
			pastTime := metav1.NewTime(time.Now().Truncate(time.Second).Add(-100 * time.Millisecond))
			updatedLease.Spec.BeginTime = &pastTime
			Expect(k8sClient.Update(ctx, updatedLease)).To(Succeed())

			// Should acquire immediately now
			_ = reconcileLease(ctx, updatedLease)

			updatedLease = getLease(ctx, lease.Name)
			Expect(updatedLease.Status.ExporterRef).NotTo(BeNil(), "Should acquire immediately after BeginTime moved to past")
			Expect(updatedLease.Status.BeginTime).NotTo(BeNil())

			// Verify that actual BeginTime is before the original futureTime (started early)
			Expect(updatedLease.Status.BeginTime.Time).To(BeTemporally("<", futureTime.Time), "Should have started before the original scheduled time")
		})
	})
})

var _ = Describe("pendingRequeueAfter", func() {
	It("should return 1s when no Pending condition exists", func() {
		lease := &jumpstarterdevv1alpha1.Lease{}
		Expect(pendingRequeueAfter(lease)).To(Equal(time.Second))
	})

	DescribeTable("should back off exponentially based on pending duration",
		func(elapsed, expected time.Duration) {
			lease := &jumpstarterdevv1alpha1.Lease{}
			meta.SetStatusCondition(&lease.Status.Conditions, metav1.Condition{
				Type:               string(jumpstarterdevv1alpha1.LeaseConditionTypePending),
				Status:             metav1.ConditionTrue,
				Reason:             "Offline",
				LastTransitionTime: metav1.NewTime(time.Now().Add(-elapsed)),
			})
			Expect(pendingRequeueAfter(lease)).To(Equal(expected))
		},
		Entry("just pending", 500*time.Millisecond, time.Second),
		Entry("1.5s", 1500*time.Millisecond, 2*time.Second),
		Entry("3s", 3*time.Second, 4*time.Second),
		Entry("6s", 6*time.Second, 8*time.Second),
		Entry("12s", 12*time.Second, 16*time.Second),
		Entry("25s (hits cap)", 25*time.Second, 30*time.Second),
		Entry("5m (capped)", 5*time.Minute, 30*time.Second),
	)
})

var _ = Describe("Lease against an exporter set with nothing warm", func() {
	const setName = "cold-pool"

	newSet := func(maxReplicas, replicas int32) *virtualtargetv1alpha1.ExporterSet {
		return &virtualtargetv1alpha1.ExporterSet{
			ObjectMeta: metav1.ObjectMeta{Name: setName, Namespace: "default"},
			Spec: virtualtargetv1alpha1.ExporterSetSpec{
				VirtualTargetClassName: "qemu",
				MinReplicas:            0,
				MaxReplicas:            maxReplicas,
				Selector:               metav1.LabelSelector{MatchLabels: map[string]string{"pool": "cold"}},
				Template: virtualtargetv1alpha1.ExporterSetTemplate{
					Metadata: virtualtargetv1alpha1.EmbeddedObjectMeta{
						Labels: map[string]string{"pool": "cold"},
					},
				},
			},
			Status: virtualtargetv1alpha1.ExporterSetStatus{Replicas: replicas},
		}
	}

	newLease := func(name string, matchLabels map[string]string) *jumpstarterdevv1alpha1.Lease {
		return &jumpstarterdevv1alpha1.Lease{
			ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: "default"},
			Spec: jumpstarterdevv1alpha1.LeaseSpec{
				ClientRef: corev1.LocalObjectReference{Name: testClient.Name},
				Selector:  metav1.LabelSelector{MatchLabels: matchLabels},
				Duration:  &metav1.Duration{Duration: 2 * time.Second},
			},
		}
	}

	createSet := func(ctx context.Context, set *virtualtargetv1alpha1.ExporterSet) {
		status := set.Status
		Expect(k8sClient.Create(ctx, set)).To(Succeed())
		set.Status = status
		Expect(k8sClient.Status().Update(ctx, set)).To(Succeed())
	}

	AfterEach(func() {
		ctx := context.Background()
		set := &virtualtargetv1alpha1.ExporterSet{
			ObjectMeta: metav1.ObjectMeta{Name: setName, Namespace: "default"},
		}
		_ = k8sClient.Delete(ctx, set)
		deleteLeases(ctx, "cold-lease", "no-pool-lease")
	})

	When("a pool could provision a matching exporter", func() {
		It("should stay pending rather than ending the lease", func() {
			ctx := context.Background()
			createSet(ctx, newSet(4, 0))

			lease := newLease("cold-lease", map[string]string{"pool": "cold"})
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updated := getLease(ctx, lease.Name)
			// Ending it here is what stopped the set from ever seeing demand:
			// countPendingLeases skips ended leases and requires Pending.
			Expect(updated.Status.Ended).To(BeFalse())
			Expect(meta.IsStatusConditionTrue(
				updated.Status.Conditions,
				string(jumpstarterdevv1alpha1.LeaseConditionTypeUnsatisfiable),
			)).To(BeFalse())

			condition := meta.FindStatusCondition(
				updated.Status.Conditions,
				string(jumpstarterdevv1alpha1.LeaseConditionTypePending),
			)
			Expect(condition).NotTo(BeNil())
			Expect(condition.Reason).To(Equal("Provisioning"))
			Expect(condition.Message).To(ContainSubstring(setName))
			// Only the named set counts the lease as demand.
			Expect(updated.Status.ExporterSetRef).To(Equal(&corev1.LocalObjectReference{Name: setName}))
		})

		DescribeTable("should stop waiting on the set when it no longer waits",
			func(stopWaiting func(context.Context, *jumpstarterdevv1alpha1.Lease), ended bool) {
				ctx := context.Background()
				createSet(ctx, newSet(4, 0))
				lease := newLease("cold-lease", map[string]string{"pool": "cold"})
				Expect(k8sClient.Create(ctx, lease)).To(Succeed())
				_ = reconcileLease(ctx, lease)
				waiting := getLease(ctx, lease.Name)
				Expect(waiting.Status.ExporterSetRef).To(Equal(&corev1.LocalObjectReference{Name: setName}))

				stopWaiting(ctx, waiting)
				_ = reconcileLease(ctx, waiting)

				updated := getLease(ctx, lease.Name)
				Expect(meta.FindStatusCondition(updated.Status.Conditions,
					string(jumpstarterdevv1alpha1.LeaseConditionTypePending))).To(BeNil())
				Expect(updated.Status.ExporterSetRef).To(BeNil())
				Expect(updated.Status.Ended).To(Equal(ended))
			},
			Entry("released", func(ctx context.Context, lease *jumpstarterdevv1alpha1.Lease) {
				lease.Spec.Release = true
				Expect(k8sClient.Update(ctx, lease)).To(Succeed())
			}, true),
			Entry("rescheduled for later", func(ctx context.Context, lease *jumpstarterdevv1alpha1.Lease) {
				lease.Spec.BeginTime = &metav1.Time{Time: time.Now().Add(time.Hour)}
				Expect(k8sClient.Update(ctx, lease)).To(Succeed())
			}, false),
			Entry("unsatisfiable once the set is gone", func(ctx context.Context, _ *jumpstarterdevv1alpha1.Lease) {
				Expect(k8sClient.Delete(ctx, &virtualtargetv1alpha1.ExporterSet{
					ObjectMeta: metav1.ObjectMeta{Name: setName, Namespace: "default"},
				})).To(Succeed())
			}, true),
		)
	})

	// A pool at its ceiling still has its members, and they match the selector,
	// so a lease waits for one of them like any other busy exporter. The pool is
	// asked only when none of them can be used: here its last member is being
	// scaled down and is not deleted yet. The set replaces it once it is gone.
	When("the pool's only member is disabled for scale-down", func() {
		It("should wait for the pool, even at its ceiling", func() {
			ctx := context.Background()
			createSet(ctx, newSet(1, 1))
			draining := &jumpstarterdevv1alpha1.Exporter{
				ObjectMeta: metav1.ObjectMeta{Name: setName + "-draining", Namespace: "default",
					Labels: map[string]string{"pool": "cold", "exporterset.jumpstarter.dev/name": setName}},
				Spec: jumpstarterdevv1alpha1.ExporterSpec{Enabled: new(false)},
			}
			Expect(k8sClient.Create(ctx, draining)).To(Succeed())
			DeferCleanup(func() { Expect(k8sClient.Delete(ctx, draining)).To(Succeed()) })

			lease := newLease("cold-lease", map[string]string{"pool": "cold"})
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			condition := meta.FindStatusCondition(
				getLease(ctx, lease.Name).Status.Conditions,
				string(jumpstarterdevv1alpha1.LeaseConditionTypePending),
			)
			Expect(condition).NotTo(BeNil())
			Expect(condition.Reason).To(Equal("Provisioning"))
			Expect(condition.Message).To(HavePrefix("All 1 exporters matching the selector are disabled; "))
		})
	})

	When("no pool matches the selector", func() {
		It("should still fail fast rather than waiting forever", func() {
			ctx := context.Background()
			createSet(ctx, newSet(4, 0))

			lease := newLease("no-pool-lease", map[string]string{"pool": "does-not-exist"})
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updated := getLease(ctx, lease.Name)
			condition := meta.FindStatusCondition(
				updated.Status.Conditions,
				string(jumpstarterdevv1alpha1.LeaseConditionTypeUnsatisfiable),
			)
			Expect(condition).NotTo(BeNil())
			Expect(condition.Status).To(Equal(metav1.ConditionTrue))
			// Not NoAccess: with nothing to approve, the policy check used to
			// report a policy problem the client does not have.
			Expect(condition.Reason).To(Equal("NoMatch"))
			Expect(condition.Message).To(ContainSubstring("pool=does-not-exist"))
			Expect(updated.Status.Ended).To(BeTrue())
		})
	})

	pendingCondition := func(ctx context.Context, name string) *metav1.Condition {
		return meta.FindStatusCondition(
			getLease(ctx, name).Status.Conditions,
			string(jumpstarterdevv1alpha1.LeaseConditionTypePending),
		)
	}

	setAvailable := func(ctx context.Context, set *virtualtargetv1alpha1.ExporterSet,
		status metav1.ConditionStatus, reason, message string) {
		meta.SetStatusCondition(&set.Status.Conditions, metav1.Condition{
			Type:               string(virtualtargetv1alpha1.ExporterSetConditionAvailable),
			Status:             status,
			ObservedGeneration: set.Generation,
			Reason:             reason,
			Message:            message,
		})
		Expect(k8sClient.Status().Update(ctx, set)).To(Succeed())
	}

	createPolicy := func(ctx context.Context, exporterLabels, clientLabels map[string]string) {
		policy := &jumpstarterdevv1alpha1.ExporterAccessPolicy{
			ObjectMeta: metav1.ObjectMeta{Name: "cold-pool-policy", Namespace: "default"},
			Spec: jumpstarterdevv1alpha1.ExporterAccessPolicySpec{
				ExporterSelector: metav1.LabelSelector{MatchLabels: exporterLabels},
				Policies: []jumpstarterdevv1alpha1.Policy{{
					From: []jumpstarterdevv1alpha1.From{{
						ClientSelector: metav1.LabelSelector{MatchLabels: clientLabels},
					}},
				}},
			},
		}
		Expect(k8sClient.Create(ctx, policy)).To(Succeed())
		DeferCleanup(func() { Expect(k8sClient.Delete(ctx, policy)).To(Succeed()) })
	}

	When("no policy approves the client for the pool's exporters", func() {
		It("should be refused before the pool is asked to provision", func() {
			ctx := context.Background()
			createSet(ctx, newSet(4, 0))
			createPolicy(ctx, map[string]string{"pool": "cold"}, map[string]string{"name": "different-client"})

			lease := newLease("cold-lease", map[string]string{"pool": "cold"})
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updated := getLease(ctx, lease.Name)
			// Pending is what the set scales on, so a lease that would be
			// refused once the exporter exists must never be pending.
			Expect(meta.IsStatusConditionTrue(
				updated.Status.Conditions,
				string(jumpstarterdevv1alpha1.LeaseConditionTypePending),
			)).To(BeFalse())
			condition := meta.FindStatusCondition(
				updated.Status.Conditions,
				string(jumpstarterdevv1alpha1.LeaseConditionTypeUnsatisfiable),
			)
			Expect(condition).NotTo(BeNil())
			Expect(condition.Reason).To(Equal("NoAccess"))
			Expect(condition.Message).To(Equal("No exporter matches the selector pool=cold; " +
				"no policy approves your client, without spot access, for the exporters these exporter sets could provision: cold-pool"))
			Expect(updated.Status.Ended).To(BeTrue())
		})

		It("should name only the first few sets it refused", func() {
			ctx := context.Background()
			for i := range 7 {
				set := newSet(4, 0)
				set.Name = fmt.Sprintf("refusing-%d", i)
				createSet(ctx, set)
				DeferCleanup(func() { Expect(k8sClient.Delete(ctx, set)).To(Succeed()) })
			}
			createPolicy(ctx, map[string]string{"pool": "cold"}, map[string]string{"name": "different-client"})

			lease := newLease("cold-lease", map[string]string{"pool": "cold"})
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			condition := meta.FindStatusCondition(
				getLease(ctx, lease.Name).Status.Conditions,
				string(jumpstarterdevv1alpha1.LeaseConditionTypeUnsatisfiable),
			)
			Expect(condition).NotTo(BeNil())
			Expect(condition.Message).To(HaveSuffix(
				": refusing-0, refusing-1, refusing-2, refusing-3, refusing-4 and 2 more"))
		})
	})

	When("the only exporter the client may use is under spot access", func() {
		It("should wait for a pool that approves it without spot access", func() {
			ctx := context.Background()
			createSet(ctx, newSet(4, 0))
			spot := &jumpstarterdevv1alpha1.Exporter{
				ObjectMeta: metav1.ObjectMeta{Name: "spot-board", Namespace: "default",
					Labels: map[string]string{"pool": "cold", "owner": "spot"}},
			}
			Expect(k8sClient.Create(ctx, spot)).To(Succeed())
			DeferCleanup(func() { Expect(k8sClient.Delete(ctx, spot)).To(Succeed()) })
			setExporterOnlineConditions(ctx, spot.Name, metav1.ConditionTrue)
			spotPolicy := &jumpstarterdevv1alpha1.ExporterAccessPolicy{
				ObjectMeta: metav1.ObjectMeta{Name: "spot-policy", Namespace: "default"},
				Spec: jumpstarterdevv1alpha1.ExporterAccessPolicySpec{
					ExporterSelector: metav1.LabelSelector{MatchLabels: map[string]string{"owner": "spot"}},
					Policies: []jumpstarterdevv1alpha1.Policy{{
						From: []jumpstarterdevv1alpha1.From{{
							ClientSelector: metav1.LabelSelector{MatchLabels: testClient.Labels},
						}},
						SpotAccess: true,
					}},
				},
			}
			Expect(k8sClient.Create(ctx, spotPolicy)).To(Succeed())
			DeferCleanup(func() { Expect(k8sClient.Delete(ctx, spotPolicy)).To(Succeed()) })
			createPolicy(ctx, map[string]string{"exporterset.jumpstarter.dev/name": setName}, testClient.Labels)

			lease := newLease("cold-lease", map[string]string{"pool": "cold"})
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			condition := pendingCondition(ctx, lease.Name)
			Expect(condition).NotTo(BeNil())
			Expect(condition.Reason).To(Equal("Provisioning"))
			Expect(condition.Message).To(HavePrefix("The only possible exporters are under spot access (i.e. spot-board)"))
		})
	})

	When("a policy approves the client for the pool's exporters", func() {
		It("should stay pending", func() {
			ctx := context.Background()
			createSet(ctx, newSet(4, 0))
			// Keyed on a label the set adds, not one from its template.
			createPolicy(ctx, map[string]string{"exporterset.jumpstarter.dev/name": setName}, testClient.Labels)

			lease := newLease("cold-lease", map[string]string{"pool": "cold"})
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			condition := pendingCondition(ctx, lease.Name)
			Expect(condition).NotTo(BeNil())
			Expect(condition.Reason).To(Equal("Provisioning"))
		})
	})

	When("the lease selects the pool by name", func() {
		It("should wait for the pool, whose members all carry its name", func() {
			ctx := context.Background()
			createSet(ctx, newSet(4, 0))

			lease := newLease("cold-lease", map[string]string{"exporterset.jumpstarter.dev/name": setName})
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			condition := pendingCondition(ctx, lease.Name)
			Expect(condition).NotTo(BeNil())
			Expect(condition.Reason).To(Equal("Provisioning"))
		})
	})

	When("a policy approves the client for exporters of the pool's provisioner", func() {
		It("should stay pending, since members are labelled with the provisioner their class names", func() {
			ctx := context.Background()
			class := &virtualtargetv1alpha1.VirtualTargetClass{
				ObjectMeta: metav1.ObjectMeta{Name: "qemu", Namespace: "default"},
				Spec:       virtualtargetv1alpha1.VirtualTargetClassSpec{Provisioner: "qemu-provisioner"},
			}
			Expect(k8sClient.Create(ctx, class)).To(Succeed())
			DeferCleanup(func() { Expect(k8sClient.Delete(ctx, class)).To(Succeed()) })
			createSet(ctx, newSet(4, 0))
			createPolicy(ctx, map[string]string{"exporterset.jumpstarter.dev/provisioner": "qemu-provisioner"}, testClient.Labels)

			lease := newLease("cold-lease", map[string]string{"pool": "cold"})
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			condition := pendingCondition(ctx, lease.Name)
			Expect(condition).NotTo(BeNil())
			Expect(condition.Reason).To(Equal("Provisioning"))
		})
	})

	When("a matching exporter exists that the client may not use", func() {
		It("should still wait for a pool whose exporters it may use", func() {
			ctx := context.Background()
			createSet(ctx, newSet(4, 0))
			static := &jumpstarterdevv1alpha1.Exporter{
				ObjectMeta: metav1.ObjectMeta{Name: "team-a-board", Namespace: "default",
					Labels: map[string]string{"pool": "cold", "owner": "team-a"}},
			}
			Expect(k8sClient.Create(ctx, static)).To(Succeed())
			DeferCleanup(func() { Expect(k8sClient.Delete(ctx, static)).To(Succeed()) })
			teamA := &jumpstarterdevv1alpha1.ExporterAccessPolicy{
				ObjectMeta: metav1.ObjectMeta{Name: "team-a-policy", Namespace: "default"},
				Spec: jumpstarterdevv1alpha1.ExporterAccessPolicySpec{
					ExporterSelector: metav1.LabelSelector{MatchLabels: map[string]string{"owner": "team-a"}},
					Policies: []jumpstarterdevv1alpha1.Policy{{
						From: []jumpstarterdevv1alpha1.From{{
							ClientSelector: metav1.LabelSelector{MatchLabels: map[string]string{"name": "team-a"}},
						}},
					}},
				},
			}
			Expect(k8sClient.Create(ctx, teamA)).To(Succeed())
			DeferCleanup(func() { Expect(k8sClient.Delete(ctx, teamA)).To(Succeed()) })
			createPolicy(ctx, map[string]string{"exporterset.jumpstarter.dev/name": setName}, testClient.Labels)

			lease := newLease("cold-lease", map[string]string{"pool": "cold"})
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			condition := pendingCondition(ctx, lease.Name)
			Expect(condition).NotTo(BeNil())
			Expect(condition.Reason).To(Equal("Provisioning"))
		})
	})

	When("the first set that could serve the lease is not working", func() {
		It("should wait on a working set instead", func() {
			ctx := context.Background()
			// Never reported on, as with a missing class or a provisioner that
			// is not running, and first by name.
			unreported := newSet(4, 0)
			unreported.Name = "a-unreported"
			createSet(ctx, unreported)
			DeferCleanup(func() { Expect(k8sClient.Delete(ctx, unreported)).To(Succeed()) })
			working := newSet(4, 0)
			createSet(ctx, working)
			setAvailable(ctx, working, metav1.ConditionTrue, "MinimumReplicasAvailable", "0/0 replicas ready")

			lease := newLease("cold-lease", map[string]string{"pool": "cold"})
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			updated := getLease(ctx, lease.Name)
			Expect(updated.Status.ExporterSetRef).To(Equal(&corev1.LocalObjectReference{Name: setName}))
			condition := pendingCondition(ctx, lease.Name)
			Expect(condition).NotTo(BeNil())
			Expect(condition.Message).To(Equal(
				"No exporter matches the selector pool=cold; exporter set cold-pool can provision one"))
		})
	})

	When("the pool's controller has never reported on it", func() {
		It("should say so in the pending message", func() {
			ctx := context.Background()
			createSet(ctx, newSet(4, 0))

			lease := newLease("cold-lease", map[string]string{"pool": "cold"})
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			condition := pendingCondition(ctx, lease.Name)
			Expect(condition).NotTo(BeNil())
			Expect(condition.Message).To(ContainSubstring("has not reported on it yet"))
			Expect(condition.Message).To(ContainSubstring("class qemu"))
		})
	})

	When("the pool reports that it cannot provision", func() {
		It("should carry the pool's own reason in the pending message", func() {
			ctx := context.Background()
			set := newSet(4, 0)
			createSet(ctx, set)
			setAvailable(ctx, set, metav1.ConditionFalse,
				"VirtualTargetClassNotFound", `VirtualTargetClass "qemu" not found`)

			lease := newLease("cold-lease", map[string]string{"pool": "cold"})
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			condition := pendingCondition(ctx, lease.Name)
			Expect(condition).NotTo(BeNil())
			Expect(condition.Reason).To(Equal("Provisioning"))
			Expect(condition.Message).To(ContainSubstring(
				`it reports VirtualTargetClassNotFound: VirtualTargetClass "qemu" not found`))
		})
	})

	// Disabling a provisioner stops its controller, and the set keeps the last
	// status it wrote, which looks healthy: only the operator's condition says
	// that nothing will provision for it.
	When("the operator has stopped the pool's controller", func() {
		It("should say so in the pending message", func() {
			ctx := context.Background()
			set := newSet(4, 0)
			createSet(ctx, set)
			meta.SetStatusCondition(&set.Status.Conditions, metav1.Condition{
				Type:    string(virtualtargetv1alpha1.ExporterSetConditionProvisionerActive),
				Status:  metav1.ConditionFalse,
				Reason:  virtualtargetv1alpha1.ExporterSetReasonProvisionerDisabled,
				Message: "provisioner qemu.jumpstarter.dev is not enabled in Jumpstarter jumpstarter",
			})
			setAvailable(ctx, set, metav1.ConditionTrue, "NoReplicasRequired", "No minimum replicas configured")

			lease := newLease("cold-lease", map[string]string{"pool": "cold"})
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			condition := pendingCondition(ctx, lease.Name)
			Expect(condition).NotTo(BeNil())
			Expect(condition.Reason).To(Equal("Provisioning"))
			Expect(condition.Message).To(Equal(
				"No exporter matches the selector pool=cold; exporter set cold-pool can provision one, " +
					"but no controller runs for it: provisioner qemu.jumpstarter.dev is not enabled in Jumpstarter jumpstarter"))
		})
	})

	When("the pool is healthy", func() {
		It("should not add anything to the pending message", func() {
			ctx := context.Background()
			set := newSet(4, 0)
			createSet(ctx, set)
			setAvailable(ctx, set, metav1.ConditionTrue, "NoReplicasRequired", "No minimum replicas configured")

			lease := newLease("cold-lease", map[string]string{"pool": "cold"})
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())
			_ = reconcileLease(ctx, lease)

			condition := pendingCondition(ctx, lease.Name)
			Expect(condition).NotTo(BeNil())
			Expect(condition.Message).To(Equal(
				"No exporter matches the selector pool=cold; exporter set cold-pool can provision one"))
		})
	})

	// A controller newer than its operator runs without the read on exporter
	// sets. The cached client never returns Forbidden for a type it cannot
	// list: it starts an informer and waits for it to sync, which it never
	// does, so the reconcile would hold the worker until its context ends.
	When("the controller is not allowed to read exporter sets", func() {
		const user = "lease-controller-without-exportersets"

		AfterEach(func() {
			ctx := context.Background()
			_ = k8sClient.Delete(ctx, &rbacv1.ClusterRoleBinding{ObjectMeta: metav1.ObjectMeta{Name: user}})
			_ = k8sClient.Delete(ctx, &rbacv1.ClusterRole{ObjectMeta: metav1.ObjectMeta{Name: user}})
		})

		It("should fall back to unsatisfiable without waiting on the read", func() {
			ctx := context.Background()
			createSet(ctx, newSet(4, 0))

			Expect(k8sClient.Create(ctx, &rbacv1.ClusterRole{
				ObjectMeta: metav1.ObjectMeta{Name: user},
				Rules: []rbacv1.PolicyRule{{
					APIGroups: []string{jumpstarterdevv1alpha1.GroupVersion.Group},
					Resources: []string{"*"},
					Verbs:     []string{"*"},
				}},
			})).To(Succeed())
			Expect(k8sClient.Create(ctx, &rbacv1.ClusterRoleBinding{
				ObjectMeta: metav1.ObjectMeta{Name: user},
				RoleRef: rbacv1.RoleRef{
					APIGroup: rbacv1.GroupName, Kind: "ClusterRole", Name: user,
				},
				Subjects: []rbacv1.Subject{{
					APIGroup: rbacv1.GroupName, Kind: rbacv1.UserKind, Name: user,
				}},
			})).To(Succeed())

			restricted := rest.CopyConfig(cfg)
			restricted.Impersonate = rest.ImpersonationConfig{UserName: user}

			cacheCtx, stopCache := context.WithCancel(ctx)
			defer stopCache()
			informers, err := cache.New(restricted, cache.Options{Scheme: k8sClient.Scheme()})
			Expect(err).NotTo(HaveOccurred())
			go func() { _ = informers.Start(cacheCtx) }()
			Expect(informers.WaitForCacheSync(cacheCtx)).To(BeTrue())

			cached, err := client.New(restricted, client.Options{
				Scheme: k8sClient.Scheme(),
				Cache:  &client.CacheOptions{Reader: informers},
			})
			Expect(err).NotTo(HaveOccurred())
			direct, err := client.New(restricted, client.Options{Scheme: k8sClient.Scheme()})
			Expect(err).NotTo(HaveOccurred())

			lease := newLease("cold-lease", map[string]string{"pool": "cold"})
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())

			reconciler := &LeaseReconciler{Client: cached, APIReader: direct, Scheme: k8sClient.Scheme()}
			request := reconcile.Request{NamespacedName: types.NamespacedName{Name: lease.Name, Namespace: "default"}}
			Eventually(func(g Gomega) {
				reconcileCtx, cancel := context.WithTimeout(ctx, 5*time.Second)
				defer cancel()
				_, err := reconciler.Reconcile(reconcileCtx, request)
				g.Expect(err).NotTo(HaveOccurred())
				g.Expect(meta.IsStatusConditionTrue(
					getLease(ctx, lease.Name).Status.Conditions,
					string(jumpstarterdevv1alpha1.LeaseConditionTypeUnsatisfiable),
				)).To(BeTrue())
			}).WithTimeout(15 * time.Second).Should(Succeed())
		})
	})

	// Once the REST mapper has cached the exporter set kinds, removing their
	// CRDs makes a list fail with NotFound rather than NoMatch.
	When("the exporter set API is gone", func() {
		It("should resolve the lease without pools", func() {
			ctx := context.Background()
			base, err := client.NewWithWatch(cfg, client.Options{Scheme: k8sClient.Scheme()})
			Expect(err).NotTo(HaveOccurred())
			gone := interceptor.NewClient(base, interceptor.Funcs{
				List: func(ctx context.Context, c client.WithWatch, list client.ObjectList, opts ...client.ListOption) error {
					if _, ok := list.(*virtualtargetv1alpha1.ExporterSetList); ok {
						return k8serrors.NewNotFound(virtualtargetv1alpha1.GroupVersion.WithResource("exportersets").GroupResource(), "")
					}
					return c.List(ctx, list, opts...)
				},
			})

			lease := newLease("cold-lease", map[string]string{"pool": "cold"})
			Expect(k8sClient.Create(ctx, lease)).To(Succeed())

			reconciler := &LeaseReconciler{Client: k8sClient, APIReader: gone, Scheme: k8sClient.Scheme()}
			_, err = reconciler.Reconcile(ctx, reconcile.Request{
				NamespacedName: types.NamespacedName{Name: lease.Name, Namespace: "default"},
			})
			Expect(err).NotTo(HaveOccurred())
			condition := meta.FindStatusCondition(
				getLease(ctx, lease.Name).Status.Conditions,
				string(jumpstarterdevv1alpha1.LeaseConditionTypeUnsatisfiable),
			)
			Expect(condition).NotTo(BeNil())
			Expect(condition.Reason).To(Equal("NoMatch"))
		})
	})
})
