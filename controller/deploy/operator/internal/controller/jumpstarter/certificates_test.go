/*
Copyright 2025. The Jumpstarter Authors.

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

	certmanagerv1 "github.com/cert-manager/cert-manager/pkg/apis/certmanager/v1"
	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	operatorv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/deploy/operator/api/v1alpha1"
)

var _ = Describe("isExternalIssuer", func() {
	It("should return false when Server is nil", func() {
		js := &operatorv1alpha1.Jumpstarter{
			Spec: operatorv1alpha1.JumpstarterSpec{
				CertManager: operatorv1alpha1.CertManagerConfig{
					Enabled: true,
				},
			},
		}
		Expect(isExternalIssuer(js)).To(BeFalse())
	})

	It("should return false when IssuerRef is nil (self-signed)", func() {
		js := &operatorv1alpha1.Jumpstarter{
			Spec: operatorv1alpha1.JumpstarterSpec{
				CertManager: operatorv1alpha1.CertManagerConfig{
					Enabled: true,
					Server: &operatorv1alpha1.ServerCertConfig{
						SelfSigned: &operatorv1alpha1.SelfSignedConfig{
							Enabled: true,
						},
					},
				},
			},
		}
		Expect(isExternalIssuer(js)).To(BeFalse())
	})

	It("should return true when IssuerRef is set", func() {
		js := &operatorv1alpha1.Jumpstarter{
			Spec: operatorv1alpha1.JumpstarterSpec{
				CertManager: operatorv1alpha1.CertManagerConfig{
					Enabled: true,
					Server: &operatorv1alpha1.ServerCertConfig{
						IssuerRef: &operatorv1alpha1.IssuerReference{
							Name: "letsencrypt-prod",
							Kind: "ClusterIssuer",
						},
					},
				},
			},
		}
		Expect(isExternalIssuer(js)).To(BeTrue())
	})
})

var _ = Describe("collectControllerDNSNames", func() {
	var r *JumpstarterReconciler

	BeforeEach(func() {
		r = &JumpstarterReconciler{}
	})

	Context("with includeInternalNames=true (self-signed mode)", func() {
		It("should include internal K8s service DNS names", func() {
			js := &operatorv1alpha1.Jumpstarter{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "jumpstarter",
					Namespace: "test-ns",
				},
				Spec: operatorv1alpha1.JumpstarterSpec{
					BaseDomain: "example.com",
				},
			}

			names := r.collectControllerDNSNames(js, true)
			Expect(names).To(ContainElements(
				"jumpstarter-controller",
				"jumpstarter-controller.test-ns",
				"jumpstarter-controller.test-ns.svc",
				"jumpstarter-controller.test-ns.svc.cluster.local",
				"grpc.example.com",
			))
		})

		It("should include both internal names and endpoint names", func() {
			js := &operatorv1alpha1.Jumpstarter{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "jumpstarter",
					Namespace: "test-ns",
				},
				Spec: operatorv1alpha1.JumpstarterSpec{
					BaseDomain: "example.com",
					Controller: operatorv1alpha1.ControllerConfig{
						GRPC: operatorv1alpha1.GRPCConfig{
							Endpoints: []operatorv1alpha1.Endpoint{
								{Address: "grpc.custom.example.com:443"},
							},
						},
					},
				},
			}

			names := r.collectControllerDNSNames(js, true)
			Expect(names).To(ContainElements(
				"jumpstarter-controller",
				"jumpstarter-controller.test-ns",
				"jumpstarter-controller.test-ns.svc",
				"jumpstarter-controller.test-ns.svc.cluster.local",
				"grpc.custom.example.com",
				"grpc.example.com",
			))
		})
	})

	Context("with includeInternalNames=false (external issuer mode)", func() {
		It("should NOT include internal K8s service DNS names", func() {
			js := &operatorv1alpha1.Jumpstarter{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "jumpstarter",
					Namespace: "test-ns",
				},
				Spec: operatorv1alpha1.JumpstarterSpec{
					BaseDomain: "example.com",
				},
			}

			names := r.collectControllerDNSNames(js, false)
			Expect(names).NotTo(ContainElement("jumpstarter-controller"))
			Expect(names).NotTo(ContainElement("jumpstarter-controller.test-ns"))
			Expect(names).NotTo(ContainElement("jumpstarter-controller.test-ns.svc"))
			Expect(names).NotTo(ContainElement("jumpstarter-controller.test-ns.svc.cluster.local"))
			Expect(names).To(ContainElement("grpc.example.com"))
		})

		It("should include only endpoint and baseDomain names", func() {
			js := &operatorv1alpha1.Jumpstarter{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "jumpstarter",
					Namespace: "test-ns",
				},
				Spec: operatorv1alpha1.JumpstarterSpec{
					BaseDomain: "example.com",
					Controller: operatorv1alpha1.ControllerConfig{
						GRPC: operatorv1alpha1.GRPCConfig{
							Endpoints: []operatorv1alpha1.Endpoint{
								{Address: "grpc.custom.example.com:443"},
							},
						},
					},
				},
			}

			names := r.collectControllerDNSNames(js, false)
			Expect(names).To(ConsistOf(
				"grpc.custom.example.com",
				"grpc.example.com",
			))
		})

		It("should return only baseDomain name when no endpoints configured", func() {
			js := &operatorv1alpha1.Jumpstarter{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "jumpstarter",
					Namespace: "test-ns",
				},
				Spec: operatorv1alpha1.JumpstarterSpec{
					BaseDomain: "example.com",
				},
			}

			names := r.collectControllerDNSNames(js, false)
			Expect(names).To(ConsistOf("grpc.example.com"))
		})
	})
})

var _ = Describe("collectRouterDNSNames", func() {
	var r *JumpstarterReconciler

	BeforeEach(func() {
		r = &JumpstarterReconciler{}
	})

	Context("with includeInternalNames=true (self-signed mode)", func() {
		It("should include internal K8s service DNS names", func() {
			js := &operatorv1alpha1.Jumpstarter{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "jumpstarter",
					Namespace: "test-ns",
				},
				Spec: operatorv1alpha1.JumpstarterSpec{
					BaseDomain: "example.com",
				},
			}

			names := r.collectRouterDNSNames(js, 0, true)
			Expect(names).To(ContainElements(
				"jumpstarter-router-0",
				"jumpstarter-router-0.test-ns",
				"jumpstarter-router-0.test-ns.svc",
				"jumpstarter-router-0.test-ns.svc.cluster.local",
				"router-0.example.com",
			))
		})

		It("should include both internal names and endpoint names with replica substitution", func() {
			js := &operatorv1alpha1.Jumpstarter{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "jumpstarter",
					Namespace: "test-ns",
				},
				Spec: operatorv1alpha1.JumpstarterSpec{
					BaseDomain: "example.com",
					Routers: operatorv1alpha1.RoutersConfig{
						GRPC: operatorv1alpha1.GRPCConfig{
							Endpoints: []operatorv1alpha1.Endpoint{
								{Address: "router-$(replica).custom.example.com:443"},
							},
						},
					},
				},
			}

			names := r.collectRouterDNSNames(js, 2, true)
			Expect(names).To(ContainElements(
				"jumpstarter-router-2",
				"jumpstarter-router-2.test-ns",
				"jumpstarter-router-2.test-ns.svc",
				"jumpstarter-router-2.test-ns.svc.cluster.local",
				"router-2.custom.example.com",
				"router-2.example.com",
			))
		})
	})

	Context("with includeInternalNames=false (external issuer mode)", func() {
		It("should NOT include internal K8s service DNS names", func() {
			js := &operatorv1alpha1.Jumpstarter{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "jumpstarter",
					Namespace: "test-ns",
				},
				Spec: operatorv1alpha1.JumpstarterSpec{
					BaseDomain: "example.com",
				},
			}

			names := r.collectRouterDNSNames(js, 0, false)
			Expect(names).NotTo(ContainElement("jumpstarter-router-0"))
			Expect(names).NotTo(ContainElement("jumpstarter-router-0.test-ns"))
			Expect(names).NotTo(ContainElement("jumpstarter-router-0.test-ns.svc"))
			Expect(names).NotTo(ContainElement("jumpstarter-router-0.test-ns.svc.cluster.local"))
			Expect(names).To(ContainElement("router-0.example.com"))
		})

		It("should include only endpoint and baseDomain names", func() {
			js := &operatorv1alpha1.Jumpstarter{
				ObjectMeta: metav1.ObjectMeta{
					Name:      "jumpstarter",
					Namespace: "test-ns",
				},
				Spec: operatorv1alpha1.JumpstarterSpec{
					BaseDomain: "example.com",
					Routers: operatorv1alpha1.RoutersConfig{
						GRPC: operatorv1alpha1.GRPCConfig{
							Endpoints: []operatorv1alpha1.Endpoint{
								{Address: "router-$(replica).custom.example.com:443"},
							},
						},
					},
				},
			}

			names := r.collectRouterDNSNames(js, 1, false)
			Expect(names).To(ConsistOf(
				"router-1.custom.example.com",
				"router-1.example.com",
			))
		})
	})
})

var _ = Describe("operator-managed CA", func() {
	const ns = "lab"
	ctx := context.Background()
	var r *JumpstarterReconciler
	var js *operatorv1alpha1.Jumpstarter

	secret := func(name, cert string) *corev1.Secret {
		return &corev1.Secret{
			ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: ns},
			Data:       map[string][]byte{"tls.crt": []byte(cert)},
		}
	}
	get := func(name string, obj client.Object) {
		GinkgoHelper()
		Expect(r.Get(ctx, client.ObjectKey{Name: name, Namespace: ns}, obj)).To(Succeed())
	}
	// caParent returns the issuer that signs the CA the servers' certificates come from.
	caParent := func() certmanagerv1.IssuerConfig {
		GinkgoHelper()
		var server, ca certmanagerv1.Certificate
		var caIssuer, parent certmanagerv1.Issuer
		get("jumpstarter-controller-tls", &server)
		get(server.Spec.IssuerRef.Name, &caIssuer)
		get(caIssuer.Spec.CA.SecretName, &ca)
		get(ca.Spec.IssuerRef.Name, &parent)
		return parent.Spec.IssuerConfig
	}

	BeforeEach(func() {
		scheme := runtime.NewScheme()
		Expect(corev1.AddToScheme(scheme)).To(Succeed())
		Expect(certmanagerv1.AddToScheme(scheme)).To(Succeed())
		Expect(operatorv1alpha1.AddToScheme(scheme)).To(Succeed())
		js = &operatorv1alpha1.Jumpstarter{
			ObjectMeta: metav1.ObjectMeta{Name: "jumpstarter", Namespace: ns, UID: "ca-test"},
			Spec: operatorv1alpha1.JumpstarterSpec{
				CertManager: operatorv1alpha1.CertManagerConfig{Enabled: true},
				Routers:     operatorv1alpha1.RoutersConfig{Replicas: new(int32(1))},
			},
		}
		c := fake.NewClientBuilder().WithScheme(scheme).
			WithObjects(js, secret("jumpstarter-ca-p384", "new CA")).Build()
		r = &JumpstarterReconciler{Client: c, Scheme: scheme}
	})

	It("self-signs the CA of a new install", func() {
		Expect(r.reconcileCertificates(ctx, js)).To(Succeed())
		Expect(caParent().SelfSigned).NotTo(BeNil())
	})

	It("has the P-256 CA of an older operator sign the new CA until it is removed", func() {
		oldCA := secret("jumpstarter-ca", "old CA")
		Expect(r.Create(ctx, oldCA)).To(Succeed())

		Expect(r.reconcileCertificates(ctx, js)).To(Succeed())
		Expect(caParent().CA).To(Equal(&certmanagerv1.CAIssuer{SecretName: "jumpstarter-ca"}))

		By("publishing only the new CA to new configs")
		var published corev1.ConfigMap
		get("jumpstarter-service-ca-cert", &published)
		Expect(published.Data).To(HaveKeyWithValue("ca.crt", "new CA"))

		By("self-signing the same CA key once the old CA is removed")
		Expect(r.Delete(ctx, oldCA)).To(Succeed())
		Expect(r.reconcileCertificates(ctx, js)).To(Succeed())
		Expect(caParent().SelfSigned).NotTo(BeNil())
		var ca certmanagerv1.Certificate
		get("jumpstarter-ca-p384", &ca)
		Expect(ca.Spec.PrivateKey.RotationPolicy).To(Equal(certmanagerv1.RotationPolicyNever))
	})

	It("lets cert-manager replace the P-256 server keys of an existing install", func() {
		Expect(r.reconcileCertificates(ctx, js)).To(Succeed())
		for _, name := range []string{"jumpstarter-controller-tls", "jumpstarter-router-0-tls"} {
			var cert certmanagerv1.Certificate
			get(name, &cert)
			Expect(cert.Spec.PrivateKey).To(Equal(&certmanagerv1.CertificatePrivateKey{
				Algorithm:      certmanagerv1.ECDSAKeyAlgorithm,
				Size:           384,
				RotationPolicy: certmanagerv1.RotationPolicyAlways,
			}), name)
		}
	})
})
