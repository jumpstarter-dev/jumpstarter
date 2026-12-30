/*
Copyright 2026. The Jumpstarter Authors.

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
	"time"

	certmanagerv1 "github.com/cert-manager/cert-manager/pkg/apis/certmanager/v1"
	cmmeta "github.com/cert-manager/cert-manager/pkg/apis/meta/v1"
	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"
	routev1 "github.com/openshift/api/route/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	"k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	operatorv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/deploy/operator/api/v1alpha1"
	"github.com/jumpstarter-dev/jumpstarter/controller/deploy/operator/internal/controller/jumpstarter/endpoints"
)

var _ = Describe("Telemetry endpoints", func() {
	ctx := context.Background()
	var r *JumpstarterReconciler
	var js *operatorv1alpha1.Jumpstarter
	const serviceName = "jumpstarter-telemetry-grpc-0"

	BeforeEach(func() {
		scheme := runtime.NewScheme()
		Expect(corev1.AddToScheme(scheme)).To(Succeed())
		Expect(networkingv1.AddToScheme(scheme)).To(Succeed())
		Expect(routev1.AddToScheme(scheme)).To(Succeed())
		Expect(certmanagerv1.AddToScheme(scheme)).To(Succeed())
		Expect(operatorv1alpha1.AddToScheme(scheme)).To(Succeed())
		js = phase3TelemetryJS("lab")
		js.UID = "telemetry-endpoint-test"
		js.Spec.BaseDomain = "example.com"
		c := fake.NewClientBuilder().WithScheme(scheme).WithObjects(js).Build()
		r = &JumpstarterReconciler{Client: c, Scheme: scheme, EndpointReconciler: &endpoints.Reconciler{
			Client: c, Scheme: scheme, IngressAvailable: true, RouteAvailable: true,
		}}
	})

	DescribeTable("generates a public endpoint using platform defaults", func(routes, ingress bool) {
		endpoints.ApplyEndpointDefaults(&js.Spec, routes, ingress)
		ep := js.Spec.Telemetry.GRPC.Endpoints[0]
		Expect(ep.Address).To(Equal("telemetry.example.com"))
		Expect(telemetryEndpointFor(js)).To(Equal("telemetry.example.com:443"))
		if routes {
			Expect(ep.Route.Enabled).To(BeTrue())
		} else {
			Expect(ep.Ingress.Enabled).To(BeTrue())
		}
	}, Entry("OpenShift", true, true), Entry("Kubernetes ingress", false, true))

	It("uses ClusterIP and advertises the domain hostname without Route or Ingress", func() {
		r.EndpointReconciler.RouteAvailable = false
		r.EndpointReconciler.IngressAvailable = false
		Expect(r.EndpointReconciler.ApplyDefaults(&js.Spec, js.Namespace)).To(Succeed())
		Expect(js.Spec.Telemetry.GRPC.Endpoints[0].ClusterIP.Enabled).To(BeTrue())
		cfg, err := r.buildConfig(ctx, js)
		Expect(err).NotTo(HaveOccurred())
		Expect(cfg.Telemetry.Endpoint).To(Equal("telemetry.example.com:443"))
		Expect(r.reconcileTelemetryServiceStage(ctx, js)).To(Succeed())
		svc := &corev1.Service{}
		Expect(r.Get(ctx, client.ObjectKey{Name: serviceName, Namespace: js.Namespace}, svc)).To(Succeed())
		Expect(svc.Spec.Type).To(Equal(corev1.ServiceTypeClusterIP))
	})

	DescribeTable("honors explicit exposure without Route or Ingress", func(endpoint operatorv1alpha1.Endpoint) {
		js.Spec.Telemetry.GRPC.Endpoints = []operatorv1alpha1.Endpoint{endpoint}
		endpoints.ApplyEndpointDefaults(&js.Spec, false, false)
		Expect(js.Spec.Telemetry.GRPC.Endpoints).To(Equal([]operatorv1alpha1.Endpoint{endpoint}))
		Expect(telemetryEndpointFor(js)).To(Equal(endpoint.Address))
	},
		Entry("NodePort", operatorv1alpha1.Endpoint{Address: "telemetry.example.com:30015", NodePort: &operatorv1alpha1.NodePortConfig{Enabled: true, Port: 30015}}),
		Entry("LoadBalancer", operatorv1alpha1.Endpoint{Address: "telemetry.example.com:443", LoadBalancer: &operatorv1alpha1.LoadBalancerConfig{Enabled: true, Port: 443}}),
	)

	It("does not enable telemetry implicitly", func() {
		js.Spec.Telemetry.Enabled = false
		endpoints.ApplyEndpointDefaults(&js.Spec, true, true)
		Expect(js.Spec.Telemetry.GRPC.Endpoints).To(BeEmpty())
	})

	It("honors an explicit endpoint without a baseDomain and uses it for discovery and TLS", func() {
		js.Spec.BaseDomain = ""
		js.Spec.Telemetry.GRPC.Endpoints = []operatorv1alpha1.Endpoint{{
			Address: "telemetry.example.net:9093", NodePort: &operatorv1alpha1.NodePortConfig{Enabled: true, Port: 30015},
		}}
		endpoints.ApplyEndpointDefaults(&js.Spec, true, true)
		Expect(js.Spec.Telemetry.GRPC.Endpoints[0].Route).To(BeNil())
		cfg, err := r.buildConfig(ctx, js)
		Expect(err).NotTo(HaveOccurred())
		Expect(cfg.Telemetry.Endpoint).To(Equal("telemetry.example.net:9093"))
		container := createTelemetryDeployment(js, "", telemetryLokiPod{}).Spec.Template.Spec.Containers[0]
		Expect(envValue(container, "GRPC_TELEMETRY_ENDPOINT")).To(Equal(cfg.Telemetry.Endpoint))
		Expect(r.collectTelemetryDNSNames(js, false)).To(Equal([]string{"telemetry.example.net"}))
	})

	It("uses the first endpoint but includes every public address in certificates", func() {
		js.Spec.Telemetry.GRPC.Endpoints = []operatorv1alpha1.Endpoint{
			{Address: "telemetry.example.net:443"}, {Address: "alternate.example.net:8443"},
		}
		Expect(telemetryEndpointFor(js)).To(Equal("telemetry.example.net:443"))
		Expect(r.collectTelemetryDNSNames(js, false)).To(ConsistOf("telemetry.example.net", "alternate.example.net"))
		Expect(r.collectTelemetryDNSNames(js, true)).To(ContainElement("jumpstarter-telemetry.lab.svc"))
	})

	It("issues an external-issuer certificate for the public hostname, without internal names", func() {
		endpoints.ApplyEndpointDefaults(&js.Spec, true, true)
		js.Spec.CertManager.Server = &operatorv1alpha1.ServerCertConfig{
			IssuerRef: &operatorv1alpha1.IssuerReference{Name: "public-ca", Kind: "ClusterIssuer"},
		}
		Expect(r.reconcileTelemetryCertificate(ctx, js, cmmeta.ObjectReference{Name: "public-ca", Kind: "ClusterIssuer"})).To(Succeed())
		cert := &certmanagerv1.Certificate{}
		Expect(r.Get(ctx, client.ObjectKey{Name: GetTelemetryCertSecretName(js), Namespace: js.Namespace}, cert)).To(Succeed())
		Expect(cert.Spec.DNSNames).To(Equal([]string{"telemetry.example.com"}))
	})

	It("strips brackets from IPv6 addresses for discovery and certificates", func() {
		js.Spec.Telemetry.GRPC.Endpoints = []operatorv1alpha1.Endpoint{{Address: "[2001:db8::1]"}}
		Expect(telemetryEndpointFor(js)).To(Equal("[2001:db8::1]:443"))
		Expect(r.collectTelemetryDNSNames(js, false)).To(ConsistOf("2001:db8::1"))

		js.Spec.CertManager.Server = &operatorv1alpha1.ServerCertConfig{
			IssuerRef: &operatorv1alpha1.IssuerReference{Name: "public-ca", Kind: "ClusterIssuer"},
		}
		Expect(r.reconcileTelemetryCertificate(ctx, js, cmmeta.ObjectReference{Name: "public-ca", Kind: "ClusterIssuer"})).To(Succeed())
		cert := &certmanagerv1.Certificate{}
		Expect(r.Get(ctx, client.ObjectKey{Name: GetTelemetryCertSecretName(js), Namespace: js.Namespace}, cert)).To(Succeed())
		Expect(cert.Spec.IPAddresses).To(Equal([]string{"2001:db8::1"}))
		Expect(cert.Spec.DNSNames).To(BeEmpty())
	})

	DescribeTable("creates only gRPC exposure", func(ep operatorv1alpha1.Endpoint, suffix string, serviceType corev1.ServiceType, externalPort int32) {
		ep.Address = "telemetry.example.com:443"
		js.Spec.Telemetry.GRPC.Endpoints = []operatorv1alpha1.Endpoint{ep}
		Expect(r.reconcileTelemetryServiceStage(ctx, js)).To(Succeed())
		service := &corev1.Service{}
		Expect(r.Get(ctx, client.ObjectKey{Name: serviceName + suffix, Namespace: js.Namespace}, service)).To(Succeed())
		Expect(service.Spec.Type).To(Equal(serviceType))
		Expect(service.Spec.Ports).To(HaveLen(1))
		Expect(service.Spec.Ports[0].Port).To(Equal(externalPort))
		Expect(service.Spec.Ports[0].TargetPort.IntValue()).To(Equal(telemetryPort))
		Expect(service.Spec.Selector).To(Equal(telemetryLabels(js)))
		if ep.NodePort != nil {
			Expect(service.Spec.Ports[0].NodePort).To(Equal(ep.NodePort.Port))
			Expect(service.Annotations).To(HaveKeyWithValue("example.com/test", "nodeport"))
		}
		if ep.Ingress != nil {
			ing := &networkingv1.Ingress{}
			Expect(r.Get(ctx, client.ObjectKey{Name: serviceName + "-ing", Namespace: js.Namespace}, ing)).To(Succeed())
			Expect(ing.Spec.Rules[0].Host).To(Equal("telemetry.example.com"))
			Expect(ing.Spec.Rules[0].HTTP.Paths[0].Backend.Service.Port.Number).To(Equal(int32(telemetryPort)))
			Expect(ing.Spec.IngressClassName).To(HaveValue(Equal("nginx")))
			Expect(ing.Annotations).To(HaveKeyWithValue("nginx.ingress.kubernetes.io/ssl-passthrough", "true"))
		}
		if ep.Route != nil {
			route := &routev1.Route{}
			Expect(r.Get(ctx, client.ObjectKey{Name: serviceName + "-route", Namespace: js.Namespace}, route)).To(Succeed())
			Expect(route.Spec.Host).To(Equal("telemetry.example.com"))
			Expect(route.Spec.TLS.Termination).To(Equal(routev1.TLSTerminationPassthrough))
			Expect(route.Spec.To.Name).To(Equal(serviceName))
		}
		Expect(r.Get(ctx, client.ObjectKey{Name: telemetryServiceName, Namespace: js.Namespace}, service)).To(Succeed())
		Expect(service.Spec.Type).To(Equal(corev1.ServiceTypeClusterIP))
		Expect(service.Spec.Ports).To(HaveLen(2), "internal scraping must remain available")
	},
		Entry("NodePort", operatorv1alpha1.Endpoint{NodePort: &operatorv1alpha1.NodePortConfig{Enabled: true, Port: 30015, Annotations: map[string]string{"example.com/test": "nodeport"}}}, "-np", corev1.ServiceTypeNodePort, int32(9093)),
		Entry("LoadBalancer", operatorv1alpha1.Endpoint{LoadBalancer: &operatorv1alpha1.LoadBalancerConfig{Enabled: true, Port: 443}}, "-lb", corev1.ServiceTypeLoadBalancer, int32(443)),
		Entry("Ingress", operatorv1alpha1.Endpoint{Ingress: &operatorv1alpha1.IngressConfig{Enabled: true, Class: "nginx"}}, "", corev1.ServiceTypeClusterIP, int32(9093)),
		Entry("Route", operatorv1alpha1.Endpoint{Route: &operatorv1alpha1.RouteConfig{Enabled: true}}, "", corev1.ServiceTypeClusterIP, int32(9093)),
		Entry("ClusterIP", operatorv1alpha1.Endpoint{ClusterIP: &operatorv1alpha1.ClusterIPConfig{Enabled: true}}, "", corev1.ServiceTypeClusterIP, int32(9093)),
	)

	DescribeTable("matches the LoadBalancer Service port to the advertised endpoint", func(address string, lb operatorv1alpha1.LoadBalancerConfig, wantPort int32, wantAddress string) {
		js.Spec.Telemetry.GRPC.Endpoints = []operatorv1alpha1.Endpoint{{Address: address, LoadBalancer: &lb}}
		Expect(r.reconcileTelemetryServiceStage(ctx, js)).To(Succeed())
		service := &corev1.Service{}
		Expect(r.Get(ctx, client.ObjectKey{Name: serviceName + "-lb", Namespace: js.Namespace}, service)).To(Succeed())
		Expect(service.Spec.Ports[0].Port).To(Equal(wantPort))
		Expect(service.Spec.Ports[0].TargetPort.IntValue()).To(Equal(telemetryPort))
		Expect(telemetryEndpointFor(js)).To(Equal(wantAddress))
	},
		Entry("portless address defaults to 443", "telemetry.example.com", operatorv1alpha1.LoadBalancerConfig{Enabled: true}, int32(443), "telemetry.example.com:443"),
		Entry("address port is honored", "telemetry.example.com:8443", operatorv1alpha1.LoadBalancerConfig{Enabled: true}, int32(8443), "telemetry.example.com:8443"),
		Entry("minimum port", "telemetry.example.com:1", operatorv1alpha1.LoadBalancerConfig{Enabled: true}, int32(1), "telemetry.example.com:1"),
		Entry("maximum port", "telemetry.example.com:65535", operatorv1alpha1.LoadBalancerConfig{Enabled: true}, int32(65535), "telemetry.example.com:65535"),
		Entry("leading zeros", "telemetry.example.com:00443", operatorv1alpha1.LoadBalancerConfig{Enabled: true}, int32(443), "telemetry.example.com:00443"),
		Entry("IPv6 without port", "[2001:db8::1]", operatorv1alpha1.LoadBalancerConfig{Enabled: true}, int32(443), "[2001:db8::1]:443"),
		Entry("explicit port wins", "telemetry.example.com", operatorv1alpha1.LoadBalancerConfig{Enabled: true, Port: 444}, int32(444), "telemetry.example.com:444"),
	)

	DescribeTable("rejects invalid LoadBalancer address ports", func(port string) {
		js.Spec.Telemetry.GRPC.Endpoints = []operatorv1alpha1.Endpoint{{
			Address:      "telemetry.example.com:" + port,
			LoadBalancer: &operatorv1alpha1.LoadBalancerConfig{Enabled: true},
		}}
		Expect(r.reconcileTelemetryServiceStage(ctx, js)).
			To(MatchError(ContainSubstring("requires a numeric port between 1 and 65535")))
		Expect(errors.IsNotFound(r.Get(ctx, client.ObjectKey{Name: serviceName + "-lb", Namespace: js.Namespace}, &corev1.Service{}))).To(BeTrue())
	},
		Entry("zero", "0"),
		Entry("negative", "-1"),
		Entry("above range", "65536"),
		Entry("int32 wraparound", "4294967739"),
		Entry("integer overflow", "999999999999999999999999"),
		Entry("nonnumeric", "https"),
		Entry("empty port", ""),
	)

	DescribeTable("rejects exposure the cluster does not provide", func(ep operatorv1alpha1.Endpoint, disable func(*endpoints.Reconciler), message string) {
		ep.Address = "telemetry.example.com:443"
		js.Spec.Telemetry.GRPC.Endpoints = []operatorv1alpha1.Endpoint{ep}
		disable(r.EndpointReconciler)
		Expect(r.EndpointReconciler.ApplyDefaults(&js.Spec, js.Namespace)).To(MatchError(ContainSubstring(message)))
	},
		Entry("Ingress", operatorv1alpha1.Endpoint{Ingress: &operatorv1alpha1.IngressConfig{Enabled: true}},
			func(er *endpoints.Reconciler) { er.IngressAvailable = false }, "Ingress API is not available"),
		Entry("Route", operatorv1alpha1.Endpoint{Route: &operatorv1alpha1.RouteConfig{Enabled: true}},
			func(er *endpoints.Reconciler) { er.RouteAvailable = false }, "Route API is not available"),
	)

	It("defaults a router IP template to ClusterIP and advertises each replica's IP", func() {
		js.Spec.BaseDomain = ""
		js.Spec.Telemetry.Enabled = false
		js.Spec.Routers.Replicas = new(int32(2))
		js.Spec.Routers.GRPC.Endpoints = []operatorv1alpha1.Endpoint{{Address: "192.0.2.$(replica):443"}}
		r.EndpointReconciler.RouteAvailable = false
		Expect(r.EndpointReconciler.ApplyDefaults(&js.Spec, js.Namespace)).To(Succeed())
		ep := js.Spec.Routers.GRPC.Endpoints[0]
		Expect(ep.Ingress).To(BeNil())
		Expect(ep.ClusterIP.Enabled).To(BeTrue())
		Expect(ep.Address).To(Equal("192.0.2.$(replica):443"))
		Expect(r.buildRouterEndpointForReplica(js, 0)).To(Equal("192.0.2.0:443"))
		Expect(r.buildRouterEndpointForReplica(js, 1)).To(Equal("192.0.2.1:443"))
	})

	It("uses both replica and endpoint indices for router Routes and certificates", func() {
		js.Spec.Routers.Replicas = new(int32(3))
		js.Spec.Routers.GRPC.Endpoints = []operatorv1alpha1.Endpoint{{}, {}, {Address: "custom-$(replica).example.net"}}
		Expect(r.EndpointReconciler.ApplyDefaults(&js.Spec, js.Namespace)).To(Succeed())
		Expect(r.reconcileServices(ctx, js)).To(Succeed())

		for suffix, host := range map[string]string{
			"": "router-2.example.com", "-1": "router-2-1.example.com", "-2": "custom-2.example.net",
		} {
			service := js.Name + "-router-2" + suffix
			route := &routev1.Route{}
			Expect(r.Get(ctx, client.ObjectKey{Name: service + "-route", Namespace: js.Namespace}, route)).To(Succeed())
			Expect(route.Spec.Host).To(Equal(host))
			Expect(route.Spec.To.Name).To(Equal(service))
		}
		Expect(r.collectRouterDNSNames(js, 2, false)).To(ConsistOf(
			"router-2.example.com", "router-2-1.example.com", "custom-2.example.net",
		))
		Expect(r.buildRouter(js)["router-2"].Endpoint).To(Equal("router-2.example.com:443"))
		Expect(js.Spec.Routers.GRPC.Endpoints[1].Address).To(Equal("router-$(replica)-1.example.com"))
	})

	It("keeps controller Ingresses and Routes separate and removes only obsolete owned resources", func() {
		ep := func(host string) operatorv1alpha1.Endpoint {
			return operatorv1alpha1.Endpoint{
				Address: host,
				Ingress: &operatorv1alpha1.IngressConfig{Enabled: true},
				Route:   &operatorv1alpha1.RouteConfig{Enabled: true},
			}
		}
		js.Spec.Controller.GRPC.Endpoints = []operatorv1alpha1.Endpoint{ep("a.example.com"), ep("b.example.com")}
		unowned := &corev1.Service{ObjectMeta: metav1.ObjectMeta{Name: "controller-grpc-2-lb", Namespace: js.Namespace}}
		Expect(r.Create(ctx, unowned)).To(Succeed())
		Expect(r.reconcileServices(ctx, js)).To(Succeed())
		key := func(name string) client.ObjectKey { return client.ObjectKey{Name: name, Namespace: js.Namespace} }
		for i, name := range []string{"controller-grpc", "controller-grpc-1"} {
			ing := &networkingv1.Ingress{}
			Expect(r.Get(ctx, key(name+"-ing"), ing)).To(Succeed())
			Expect(ing.Spec.Rules[0].Host).To(Equal(js.Spec.Controller.GRPC.Endpoints[i].Address))
			Expect(ing.Spec.Rules[0].HTTP.Paths[0].Backend.Service.Name).To(Equal(name))
			route := &routev1.Route{}
			Expect(r.Get(ctx, key(name+"-route"), route)).To(Succeed())
			Expect(route.Spec.To.Name).To(Equal(name))
			Expect(route.Spec.Host).To(Equal(js.Spec.Controller.GRPC.Endpoints[i].Address))
		}

		js.Spec.Controller.GRPC.Endpoints = js.Spec.Controller.GRPC.Endpoints[:1]
		js.Spec.Controller.GRPC.Endpoints[0].Ingress = nil
		Expect(r.reconcileServices(ctx, js)).To(Succeed())
		Expect(r.Get(ctx, key("controller-grpc"), &corev1.Service{})).To(Succeed())
		Expect(r.Get(ctx, key("controller-grpc-route"), &routev1.Route{})).To(Succeed())
		Expect(errors.IsNotFound(r.Get(ctx, key("controller-grpc-ing"), &networkingv1.Ingress{}))).To(BeTrue())
		Expect(errors.IsNotFound(r.Get(ctx, key("controller-grpc-1"), &corev1.Service{}))).To(BeTrue())
		Expect(errors.IsNotFound(r.Get(ctx, key("controller-grpc-1-ing"), &networkingv1.Ingress{}))).To(BeTrue())
		Expect(errors.IsNotFound(r.Get(ctx, key("controller-grpc-1-route"), &routev1.Route{}))).To(BeTrue())
		Expect(r.Get(ctx, key(unowned.Name), unowned)).To(Succeed())
	})

	It("updates NodePorts and cleans up removed endpoints and networking methods", func() {
		js.Spec.Telemetry.GRPC.Endpoints = []operatorv1alpha1.Endpoint{
			{Address: "telemetry.example.com:30015", NodePort: &operatorv1alpha1.NodePortConfig{Enabled: true, Port: 30015}},
			{Address: "alternate.example.com", Ingress: &operatorv1alpha1.IngressConfig{Enabled: true}, Route: &operatorv1alpha1.RouteConfig{Enabled: true}},
		}
		Expect(r.reconcileTelemetryServiceStage(ctx, js)).To(Succeed())
		js.Spec.Telemetry.GRPC.Endpoints = js.Spec.Telemetry.GRPC.Endpoints[:1]
		js.Spec.Telemetry.GRPC.Endpoints[0].NodePort.Port = 30016
		Expect(r.reconcileTelemetryServiceStage(ctx, js)).To(Succeed())
		service := &corev1.Service{}
		Expect(r.Get(ctx, client.ObjectKey{Name: serviceName + "-np", Namespace: js.Namespace}, service)).To(Succeed())
		Expect(service.Spec.Ports[0].NodePort).To(Equal(int32(30016)))
		Expect(errors.IsNotFound(r.Get(ctx, client.ObjectKey{Name: "jumpstarter-telemetry-grpc-1", Namespace: js.Namespace}, &corev1.Service{}))).To(BeTrue())
		Expect(errors.IsNotFound(r.Get(ctx, client.ObjectKey{Name: "jumpstarter-telemetry-grpc-1-ing", Namespace: js.Namespace}, &networkingv1.Ingress{}))).To(BeTrue())
		Expect(errors.IsNotFound(r.Get(ctx, client.ObjectKey{Name: "jumpstarter-telemetry-grpc-1-route", Namespace: js.Namespace}, &routev1.Route{}))).To(BeTrue())

		// User labels must not prevent cleanup, and unowned Services must survive it.
		service.Labels = map[string]string{"app": "custom"}
		Expect(r.Update(ctx, service)).To(Succeed())
		unowned := &corev1.Service{ObjectMeta: metav1.ObjectMeta{Name: "jumpstarter-telemetry-grpc-user", Namespace: js.Namespace}}
		Expect(r.Create(ctx, unowned)).To(Succeed())
		js.Spec.Telemetry.Enabled = false
		Expect(r.reconcileTelemetryServiceStage(ctx, js)).To(Succeed())
		Expect(errors.IsNotFound(r.Get(ctx, client.ObjectKey{Name: serviceName + "-np", Namespace: js.Namespace}, &corev1.Service{}))).To(BeTrue())
		Expect(r.Get(ctx, client.ObjectKeyFromObject(unowned), unowned)).To(Succeed())
	})

	It("accepts keepalive on all gRPC components and only applies the controller settings", func() {
		ns := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{GenerateName: "grpc-keepalive-"}}
		Expect(k8sClient.Create(ctx, ns)).To(Succeed())
		DeferCleanup(k8sClient.Delete, ctx, ns)
		js.Namespace, js.UID, js.ResourceVersion = ns.Name, "", ""
		keepalive := func(timeout time.Duration) *operatorv1alpha1.GRPCKeepaliveConfig {
			return &operatorv1alpha1.GRPCKeepaliveConfig{Timeout: &metav1.Duration{Duration: timeout}}
		}
		js.Spec.Controller.GRPC.Keepalive = keepalive(10 * time.Second)
		js.Spec.Routers.GRPC.Keepalive = keepalive(20 * time.Second)
		js.Spec.Telemetry.GRPC.Keepalive = keepalive(30 * time.Second)
		Expect(k8sClient.Create(ctx, js)).To(Succeed())
		DeferCleanup(k8sClient.Delete, ctx, js)
		Expect(js.Spec.Telemetry.GRPC.Keepalive).NotTo(BeNil())
		Expect(js.Spec.Telemetry.GRPC.Keepalive.Timeout).To(Equal(keepalive(30 * time.Second).Timeout))

		endpoints.ApplyEndpointDefaults(&js.Spec, true, true)
		cfg, err := r.buildConfig(ctx, js)
		Expect(err).NotTo(HaveOccurred())
		Expect(cfg.Grpc.Keepalive.Timeout).To(Equal("10s"))
		before := createTelemetryDeployment(js, "", telemetryLokiPod{})
		js.Spec.Telemetry.GRPC.Keepalive = nil
		Expect(createTelemetryDeployment(js, "", telemetryLokiPod{}).Spec).To(Equal(before.Spec))
	})

	It("accepts an omitted telemetry address and derives it before discovery and certificate generation", func() {
		ns := &corev1.Namespace{ObjectMeta: metav1.ObjectMeta{GenerateName: "telemetry-endpoint-"}}
		Expect(k8sClient.Create(ctx, ns)).To(Succeed())
		DeferCleanup(k8sClient.Delete, ctx, ns)
		js.Namespace, js.UID, js.ResourceVersion = ns.Name, "", ""
		js.Spec.Telemetry.GRPC.Endpoints = []operatorv1alpha1.Endpoint{{NodePort: &operatorv1alpha1.NodePortConfig{Enabled: true, Port: 30015}}}
		Expect(k8sClient.Create(ctx, js)).To(Succeed())
		DeferCleanup(k8sClient.Delete, ctx, js)
		Expect(r.EndpointReconciler.ApplyDefaults(&js.Spec, js.Namespace)).To(Succeed())
		ep := js.Spec.Telemetry.GRPC.Endpoints[0]
		Expect(ep.NodePort.Port).To(Equal(int32(30015)))
		Expect(ep.Route).To(BeNil())
		Expect(telemetryEndpointFor(js)).To(Equal("telemetry.example.com:443"))
		Expect(r.collectTelemetryDNSNames(js, false)).To(Equal([]string{"telemetry.example.com"}))
	})

	It("rejects a missing primary address before creating Services", func() {
		js.Spec.BaseDomain = ""
		js.Spec.Telemetry.GRPC.Endpoints = []operatorv1alpha1.Endpoint{{}}
		Expect(r.Update(ctx, js)).To(Succeed())
		_, err := r.Reconcile(ctx, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(js)})
		Expect(err).To(MatchError(ContainSubstring("spec.telemetry.grpc.endpoints[0] requires an address or spec.baseDomain")))
		services := &corev1.ServiceList{}
		Expect(r.List(ctx, services, client.InNamespace(js.Namespace))).To(Succeed())
		Expect(services.Items).To(BeEmpty())
	})

	It("suspends advertisement without removing exposure Services", func() {
		endpoints.ApplyEndpointDefaults(&js.Spec, true, true)
		Expect(r.reconcileTelemetryServiceStage(ctx, js)).To(Succeed())
		js.Spec.Telemetry.Replicas = new(int32(0))
		cfg, err := r.buildConfig(ctx, js)
		Expect(err).NotTo(HaveOccurred())
		Expect(cfg.Telemetry).To(BeNil())
		Expect(r.reconcileTelemetryServiceStage(ctx, js)).To(Succeed())
		Expect(r.Get(ctx, client.ObjectKey{Name: serviceName, Namespace: js.Namespace}, &corev1.Service{})).To(Succeed())
	})

	It("requires explicit exposure when no baseDomain is configured", func() {
		js.Spec.BaseDomain = ""
		endpoints.ApplyEndpointDefaults(&js.Spec, false, false)
		Expect(telemetryEndpointFor(js)).To(BeEmpty())
		_, err := r.buildConfig(ctx, js)
		Expect(err).To(MatchError(ContainSubstring("telemetry requires spec.telemetry.grpc.endpoints")))
		js.Spec.CertManager.Server = &operatorv1alpha1.ServerCertConfig{IssuerRef: &operatorv1alpha1.IssuerReference{Name: "public-ca"}}
		Expect(r.reconcileTelemetryCertificate(ctx, js, cmmeta.ObjectReference{Name: "public-ca"})).To(MatchError(ContainSubstring("telemetry requires a public")))
	})

})
