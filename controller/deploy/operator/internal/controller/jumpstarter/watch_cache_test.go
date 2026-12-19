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
	"net/http"
	"strings"
	"sync"
	"time"

	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	apiserverv1beta1 "k8s.io/apiserver/pkg/apis/apiserver/v1beta1"
	"k8s.io/client-go/rest"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/cache"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/config"
	metricsserver "sigs.k8s.io/controller-runtime/pkg/metrics/server"

	operatorv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/deploy/operator/api/v1alpha1"
	"github.com/jumpstarter-dev/jumpstarter/controller/deploy/operator/internal/controller/jumpstarter/endpoints"
)

// apiTraffic records when the manager last sent a request, and the GETs of
// whole Secret or ConfigMap collections, which is how an informer lists and
// watches them, with their Accept header.
type apiTraffic struct {
	mu    sync.Mutex
	last  time.Time
	reads []string
}

func (a *apiTraffic) collectionReads() []string {
	a.mu.Lock()
	defer a.mu.Unlock()
	return append([]string(nil), a.reads...)
}

// idle reports whether the manager has sent nothing for a second. Every
// reconcile reads the CA Secret or ConfigMap from the API server, so an idle
// manager has run the reconciles its own writes queued.
func (a *apiTraffic) idle() bool {
	a.mu.Lock()
	defer a.mu.Unlock()
	return time.Since(a.last) > time.Second
}

type recordingTransport struct {
	next    http.RoundTripper
	traffic *apiTraffic
}

func (t recordingTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	t.traffic.mu.Lock()
	t.traffic.last = time.Now()
	path := req.URL.Path
	if req.Method == http.MethodGet && (strings.HasSuffix(path, "/secrets") || strings.HasSuffix(path, "/configmaps")) {
		t.traffic.reads = append(t.traffic.reads, path+" Accept: "+req.Header.Get("Accept"))
	}
	t.traffic.mu.Unlock()
	return t.next.RoundTrip(req)
}

var _ = Describe("Jumpstarter manager — Secret and ConfigMap watches", func() {
	It("follows rotated CA Secrets and ConfigMaps while caching only their metadata", func() {
		ns := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{GenerateName: "watch-cache-"}}
		Expect(k8sClient.Create(ctx, ns)).To(Succeed())
		DeferCleanup(func() { _ = k8sClient.Delete(ctx, ns) })

		traffic := &apiTraffic{}
		mgrCfg := rest.CopyConfig(cfg)
		mgrCfg.Wrap(func(rt http.RoundTripper) http.RoundTripper {
			return recordingTransport{next: rt, traffic: traffic}
		})

		mgr, err := ctrl.NewManager(mgrCfg, ctrl.Options{
			Scheme: k8sClient.Scheme(),
			Client: ClientOptions(),
			// Leaves the Jumpstarters of other specs alone.
			Cache:      cache.Options{DefaultNamespaces: map[string]cache.Config{ns.Name: {}}},
			Metrics:    metricsserver.Options{BindAddress: "0"},
			Controller: config.Controller{SkipNameValidation: new(true)},
		})
		Expect(err).NotTo(HaveOccurred())
		Expect((&JumpstarterReconciler{
			Client:             mgr.GetClient(),
			Scheme:             mgr.GetScheme(),
			EndpointReconciler: endpoints.NewReconciler(mgr.GetClient(), mgr.GetScheme(), mgrCfg),
		}).SetupWithManager(mgr)).To(Succeed())

		mgrCtx, stop := context.WithCancel(ctx)
		done := make(chan error, 1)
		go func() { done <- mgr.Start(mgrCtx) }()
		DeferCleanup(func() {
			stop()
			Expect(<-done).To(Succeed())
		})

		secret := &corev1.Secret{
			ObjectMeta: metav1.ObjectMeta{Name: "ca", Namespace: ns.Name},
			Data:       map[string][]byte{"tls.crt": []byte(testPEM)},
		}
		Expect(k8sClient.Create(ctx, secret)).To(Succeed())
		configMap := &corev1.ConfigMap{
			ObjectMeta: metav1.ObjectMeta{Name: "ca", Namespace: ns.Name},
			Data:       map[string]string{"ca.crt": testPEM},
		}
		Expect(k8sClient.Create(ctx, configMap)).To(Succeed())
		authenticator := func(issuer string) apiserverv1beta1.JWTAuthenticator {
			return apiserverv1beta1.JWTAuthenticator{
				Issuer: apiserverv1beta1.Issuer{URL: issuer, Audiences: []string{"jumpstarter-cli"}},
				ClaimMappings: apiserverv1beta1.ClaimMappings{
					Username: apiserverv1beta1.PrefixedClaimOrExpression{Claim: "preferred_username", Prefix: new("oidc:")},
				},
			}
		}
		Expect(k8sClient.Create(ctx, &operatorv1alpha1.Jumpstarter{
			ObjectMeta: metav1.ObjectMeta{Name: "watch-cache", Namespace: ns.Name},
			Spec: operatorv1alpha1.JumpstarterSpec{
				BaseDomain: "example.com",
				Controller: operatorv1alpha1.ControllerConfig{
					Image:    "quay.io/jumpstarter/jumpstarter:latest",
					Replicas: new(int32(1)),
					GRPC:     operatorv1alpha1.GRPCConfig{Endpoints: []operatorv1alpha1.Endpoint{{Address: "controller"}}},
				},
				Routers: operatorv1alpha1.RoutersConfig{
					Image:    "quay.io/jumpstarter/jumpstarter:latest",
					Replicas: new(int32(1)),
					GRPC:     operatorv1alpha1.GRPCConfig{Endpoints: []operatorv1alpha1.Endpoint{{Address: "router"}}},
				},
				Authentication: operatorv1alpha1.AuthenticationConfig{
					JWT: []operatorv1alpha1.JWTAuthenticatorConfig{
						{
							JWTAuthenticator:           authenticator("https://secret.example.com"),
							CertificateAuthoritySecret: &operatorv1alpha1.SecretKeySelector{Name: "ca", Key: "tls.crt"},
						},
						{
							JWTAuthenticator:              authenticator("https://configmap.example.com"),
							CertificateAuthorityConfigMap: &operatorv1alpha1.ConfigMapKeySelector{Name: "ca", Key: "ca.crt"},
						},
					},
				},
			},
		})).To(Succeed())

		controllerConfig := func(g Gomega) string {
			cm := &corev1.ConfigMap{}
			g.Expect(k8sClient.Get(ctx, types.NamespacedName{Name: "jumpstarter-controller", Namespace: ns.Name}, cm)).To(Succeed())
			return cm.Data["config"]
		}
		Eventually(controllerConfig).WithTimeout(10 * time.Second).Should(ContainSubstring("BEGIN CERTIFICATE"))

		// Only the watch can pick up a rotation made once the manager is idle.
		// Sooner, a reconcile queued by the operator's own writes reads the new CA.
		rotate := func(obj client.Object) {
			Eventually(traffic.idle).WithTimeout(20 * time.Second).Should(BeTrue())
			before := controllerConfig(Default)
			Expect(k8sClient.Update(ctx, obj)).To(Succeed())
			Eventually(controllerConfig).WithTimeout(10 * time.Second).ShouldNot(Equal(before))
		}
		secret.Data["tls.crt"] = []byte(testPEM2)
		rotate(secret)
		configMap.Data["ca.crt"] = testPEM2
		rotate(configMap)

		Expect(traffic.collectionReads()).To(HaveEach(ContainSubstring("as=PartialObjectMetadata")))
	})
})
