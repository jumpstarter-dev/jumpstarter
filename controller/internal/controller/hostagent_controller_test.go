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

package controller

import (
	"context"

	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/oidc"
)

var _ = Describe("HostAgent Controller", func() {
	const name = "mac-lab-07"
	ctx := context.Background()
	key := types.NamespacedName{Name: name, Namespace: "default"}

	newReconciler := func() *HostAgentReconciler {
		signer, err := oidc.NewSignerFromSeed([]byte{}, "https://example.com", "dummy")
		Expect(err).NotTo(HaveOccurred())
		return &HostAgentReconciler{Client: k8sClient, Scheme: k8sClient.Scheme(), Signer: signer}
	}

	BeforeEach(func() {
		Expect(k8sClient.Create(ctx, &jumpstarterdevv1alpha1.HostAgent{
			ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: "default"},
		})).To(Succeed())
	})

	AfterEach(func() {
		agent := &jumpstarterdevv1alpha1.HostAgent{}
		Expect(k8sClient.Get(ctx, key, agent)).To(Succeed())
		Expect(k8sClient.Delete(ctx, agent)).To(Succeed())
		// envtest runs no garbage collector, so owned Secrets stay behind.
		for _, secret := range []string{name + "-hostagent", name + "-hostagent-dial"} {
			_ = k8sClient.Delete(ctx, &corev1.Secret{
				ObjectMeta: metav1.ObjectMeta{Name: secret, Namespace: "default"},
			})
		}
	})

	It("mints distinct agent and dial credentials", func() {
		_, err := newReconciler().Reconcile(ctx, reconcile.Request{NamespacedName: key})
		Expect(err).NotTo(HaveOccurred())

		agent := &jumpstarterdevv1alpha1.HostAgent{}
		Expect(k8sClient.Get(ctx, key, agent)).To(Succeed())
		Expect(agent.Status.Credential).NotTo(BeNil())
		Expect(agent.Status.Credential.Name).To(Equal(name + "-hostagent"))
		Expect(agent.Status.DialCredential).NotTo(BeNil())
		Expect(agent.Status.DialCredential.Name).To(Equal(name + "-hostagent-dial"))
		Expect(agent.Status.TokenExpiresAt).NotTo(BeNil())

		var own, dial corev1.Secret
		Expect(k8sClient.Get(ctx, types.NamespacedName{Namespace: "default", Name: name + "-hostagent"}, &own)).To(Succeed())
		Expect(k8sClient.Get(ctx, types.NamespacedName{Namespace: "default", Name: name + "-hostagent-dial"}, &dial)).To(Succeed())
		Expect(own.Data[TokenKey]).NotTo(BeEmpty())
		Expect(dial.Data[TokenKey]).NotTo(BeEmpty())
		Expect(own.Data[TokenKey]).NotTo(Equal(dial.Data[TokenKey]))

		By("owning both Secrets, so deleting the HostAgent removes them")
		for _, s := range []corev1.Secret{own, dial} {
			Expect(s.OwnerReferences).To(HaveLen(1))
			Expect(s.OwnerReferences[0].UID).To(Equal(agent.UID))
		}
	})

	It("does not touch agent-reported status", func() {
		r := newReconciler()
		_, err := r.Reconcile(ctx, reconcile.Request{NamespacedName: key})
		Expect(err).NotTo(HaveOccurred())

		agent := &jumpstarterdevv1alpha1.HostAgent{}
		Expect(k8sClient.Get(ctx, key, agent)).To(Succeed())
		agent.Status.OS = "macos"
		agent.Status.Instances = []string{"a"}
		Expect(k8sClient.Status().Update(ctx, agent)).To(Succeed())

		_, err = r.Reconcile(ctx, reconcile.Request{NamespacedName: key})
		Expect(err).NotTo(HaveOccurred())
		Expect(k8sClient.Get(ctx, key, agent)).To(Succeed())
		Expect(agent.Status.OS).To(Equal("macos"))
		Expect(agent.Status.Instances).To(Equal([]string{"a"}))
	})
})
