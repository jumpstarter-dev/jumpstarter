/*
Copyright 2026.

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
	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"

	rbacv1 "k8s.io/api/rbac/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"

	operatorv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/deploy/operator/api/v1alpha1"
	"github.com/jumpstarter-dev/jumpstarter/controller/deploy/operator/internal/controller/jumpstarter/endpoints"
)

var _ = Describe("Login route TLS secret RBAC", func() {
	const namespace = "default"

	It("lets the ingress router read the login TLS secret only while a Route refers to it", func() {
		js := &operatorv1alpha1.Jumpstarter{
			ObjectMeta: metav1.ObjectMeta{Name: "login-tls-rbac", Namespace: namespace},
			Spec:       operatorv1alpha1.JumpstarterSpec{BaseDomain: "example.com"},
		}
		Expect(k8sClient.Create(ctx, js)).To(Succeed())
		DeferCleanup(func() { Expect(k8sClient.Delete(ctx, js)).To(Succeed()) })

		js.Spec.Controller.Login.TLS = &operatorv1alpha1.LoginTLSConfig{SecretName: "login-cert"}
		js.Spec.Controller.Login.Endpoints = []operatorv1alpha1.Endpoint{{
			Address: "login.example.com",
			Route:   &operatorv1alpha1.RouteConfig{Enabled: true},
		}}
		r := &JumpstarterReconciler{
			Client:             k8sClient,
			Scheme:             k8sClient.Scheme(),
			EndpointReconciler: &endpoints.Reconciler{Client: k8sClient, Scheme: k8sClient.Scheme(), RouteAvailable: true},
		}
		key := types.NamespacedName{Name: "login-tls-rbac-login-tls-reader", Namespace: namespace}

		Expect(r.reconcileRBAC(ctx, js)).To(Succeed())

		role := &rbacv1.Role{}
		Expect(k8sClient.Get(ctx, key, role)).To(Succeed())
		Expect(role.Rules).To(Equal([]rbacv1.PolicyRule{{
			APIGroups:     []string{""},
			Resources:     []string{"secrets"},
			ResourceNames: []string{"login-cert"},
			Verbs:         []string{"get", "list", "watch"},
		}}))
		binding := &rbacv1.RoleBinding{}
		Expect(k8sClient.Get(ctx, key, binding)).To(Succeed())
		Expect(binding.RoleRef.Name).To(Equal(key.Name))
		Expect(binding.Subjects).To(Equal([]rbacv1.Subject{
			{Kind: "ServiceAccount", Name: "router", Namespace: "openshift-ingress"},
		}))

		js.Spec.Controller.Login.TLS = nil
		Expect(r.reconcileRBAC(ctx, js)).To(Succeed())

		Expect(apierrors.IsNotFound(k8sClient.Get(ctx, key, &rbacv1.Role{}))).To(BeTrue())
		Expect(apierrors.IsNotFound(k8sClient.Get(ctx, key, &rbacv1.RoleBinding{}))).To(BeTrue())
	})
})
