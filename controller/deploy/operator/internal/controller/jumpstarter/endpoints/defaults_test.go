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

package endpoints

import (
	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"

	operatorv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/deploy/operator/api/v1alpha1"
)

var _ = Describe("ApplyEndpointDefaults", func() {
	DescribeTable("defaults the networking method for explicit addresses without a base domain",
		func(routes, ingress bool, expected operatorv1alpha1.Endpoint) {
			spec := &operatorv1alpha1.JumpstarterSpec{Telemetry: &operatorv1alpha1.TelemetryConfig{Enabled: true}}
			configs := []*operatorv1alpha1.GRPCConfig{&spec.Controller.GRPC, &spec.Routers.GRPC, &spec.Telemetry.GRPC}
			if expected.Address == "" {
				expected.Address = "external.example.com:8443"
			}
			for _, cfg := range configs {
				cfg.Endpoints = []operatorv1alpha1.Endpoint{{Address: expected.Address}}
			}
			r := Reconciler{RouteAvailable: routes, IngressAvailable: ingress}
			Expect(r.ApplyDefaults(spec, "lab")).To(Succeed())
			for _, cfg := range configs {
				Expect(cfg.Endpoints).To(Equal([]operatorv1alpha1.Endpoint{expected}))
			}
		},
		Entry("Route", true, true, operatorv1alpha1.Endpoint{Route: &operatorv1alpha1.RouteConfig{Enabled: true}}),
		Entry("Ingress", false, true, operatorv1alpha1.Endpoint{Ingress: &operatorv1alpha1.IngressConfig{Enabled: true}}),
		Entry("ClusterIP", false, false, operatorv1alpha1.Endpoint{ClusterIP: &operatorv1alpha1.ClusterIPConfig{Enabled: true}}),
		Entry("IPv4 with Ingress available", false, true, operatorv1alpha1.Endpoint{
			Address: "192.0.2.10:443", ClusterIP: &operatorv1alpha1.ClusterIPConfig{Enabled: true},
		}),
		Entry("IPv6 with Route and Ingress available", true, true, operatorv1alpha1.Endpoint{
			Address: "[2001:db8::1]:8443", ClusterIP: &operatorv1alpha1.ClusterIPConfig{Enabled: true},
		}),
	)

	It("derives distinct hostnames from a discovered domain and preserves explicit methods", func() {
		spec := &operatorv1alpha1.JumpstarterSpec{Telemetry: &operatorv1alpha1.TelemetryConfig{Enabled: true}}
		configs := map[string]*operatorv1alpha1.GRPCConfig{
			"grpc": &spec.Controller.GRPC, "router-$(replica)": &spec.Routers.GRPC, "telemetry": &spec.Telemetry.GRPC,
		}
		for _, cfg := range configs {
			cfg.Endpoints = []operatorv1alpha1.Endpoint{
				{LoadBalancer: &operatorv1alpha1.LoadBalancerConfig{Enabled: true, Port: 8443}}, {},
			}
		}
		r := Reconciler{RouteAvailable: true, DefaultBaseDomain: "apps.example.com"}
		Expect(r.ApplyDefaults(spec, "lab")).To(Succeed())
		for label, cfg := range configs {
			Expect(cfg.Endpoints[0].Address).To(Equal(label + ".jumpstarter.lab.apps.example.com"))
			Expect(cfg.Endpoints[0].LoadBalancer.Port).To(Equal(int32(8443)))
			Expect(cfg.Endpoints[0].Route).To(BeNil())
			Expect(cfg.Endpoints[1].Address).To(Equal(label + "-1.jumpstarter.lab.apps.example.com"))
			Expect(cfg.Endpoints[1].Route.Enabled).To(BeTrue())
		}
	})

	It("requires a primary address after domain discovery", func() {
		spec := &operatorv1alpha1.JumpstarterSpec{Telemetry: &operatorv1alpha1.TelemetryConfig{Enabled: true}}
		r := Reconciler{}
		Expect(r.ApplyDefaults(spec, "lab")).To(MatchError(ContainSubstring("telemetry requires spec.telemetry.grpc.endpoints")))
		for _, component := range []struct {
			name string
			cfg  *operatorv1alpha1.GRPCConfig
		}{
			{"telemetry", &spec.Telemetry.GRPC}, {"controller", &spec.Controller.GRPC}, {"routers", &spec.Routers.GRPC},
		} {
			component.cfg.Endpoints = []operatorv1alpha1.Endpoint{{}}
			Expect(r.ApplyDefaults(spec, "lab")).To(MatchError(ContainSubstring("spec." + component.name + ".grpc.endpoints[0] requires an address")))
			component.cfg.Endpoints[0].Address = "provided.example.com"
		}
		Expect(r.ApplyDefaults(spec, "lab")).To(Succeed())
	})

	It("allows additional addressless Services but requires a hostname for routing", func() {
		spec := &operatorv1alpha1.JumpstarterSpec{}
		spec.Controller.GRPC.Endpoints = []operatorv1alpha1.Endpoint{
			{Address: "grpc.example.com"},
			{LoadBalancer: &operatorv1alpha1.LoadBalancerConfig{Enabled: true}},
		}
		r := Reconciler{IngressAvailable: true}
		Expect(r.ApplyDefaults(spec, "lab")).To(Succeed())
		spec.Controller.GRPC.Endpoints[1].Ingress = &operatorv1alpha1.IngressConfig{Enabled: true}
		Expect(r.ApplyDefaults(spec, "lab")).To(MatchError(ContainSubstring("spec.controller.grpc.endpoints[1] requires an address")))
	})

	Context("when baseDomain is empty", func() {
		It("should skip endpoint generation", func() {
			spec := &operatorv1alpha1.JumpstarterSpec{BaseDomain: ""}

			ApplyEndpointDefaults(spec, true, true)

			Expect(spec.Controller.GRPC.Endpoints).To(BeEmpty())
			Expect(spec.Routers.GRPC.Endpoints).To(BeEmpty())
			Expect(spec.Controller.Login.Endpoints).To(BeEmpty())
		})
	})

	Context("when baseDomain is set and no endpoints exist", func() {
		It("should generate controller endpoint with Route when available", func() {
			spec := &operatorv1alpha1.JumpstarterSpec{BaseDomain: "example.com"}

			ApplyEndpointDefaults(spec, true, true)

			Expect(spec.Controller.GRPC.Endpoints).To(HaveLen(1))
			Expect(spec.Controller.GRPC.Endpoints[0].Address).To(Equal("grpc.example.com"))
			Expect(spec.Controller.GRPC.Endpoints[0].Route).NotTo(BeNil())
			Expect(spec.Controller.GRPC.Endpoints[0].Route.Enabled).To(BeTrue())
		})

		It("should generate controller endpoint with Ingress when Route unavailable", func() {
			spec := &operatorv1alpha1.JumpstarterSpec{BaseDomain: "example.com"}

			ApplyEndpointDefaults(spec, false, true)

			Expect(spec.Controller.GRPC.Endpoints).To(HaveLen(1))
			Expect(spec.Controller.GRPC.Endpoints[0].Ingress).NotTo(BeNil())
			Expect(spec.Controller.GRPC.Endpoints[0].Ingress.Enabled).To(BeTrue())
		})

		It("should fallback to ClusterIP when neither Route nor Ingress available", func() {
			spec := &operatorv1alpha1.JumpstarterSpec{BaseDomain: "example.com"}

			ApplyEndpointDefaults(spec, false, false)

			Expect(spec.Controller.GRPC.Endpoints).To(HaveLen(1))
			Expect(spec.Controller.GRPC.Endpoints[0].ClusterIP).NotTo(BeNil())
			Expect(spec.Controller.GRPC.Endpoints[0].ClusterIP.Enabled).To(BeTrue())
		})

		It("should generate router endpoint with $(replica) placeholder", func() {
			spec := &operatorv1alpha1.JumpstarterSpec{BaseDomain: "example.com"}

			ApplyEndpointDefaults(spec, true, true)

			Expect(spec.Routers.GRPC.Endpoints).To(HaveLen(1))
			Expect(spec.Routers.GRPC.Endpoints[0].Address).To(Equal("router-$(replica).example.com"))
			Expect(spec.Routers.GRPC.Endpoints[0].Route).NotTo(BeNil())
			Expect(spec.Routers.GRPC.Endpoints[0].Route.Enabled).To(BeTrue())
		})

		It("should generate login endpoint with Route when available", func() {
			spec := &operatorv1alpha1.JumpstarterSpec{BaseDomain: "example.com"}

			ApplyEndpointDefaults(spec, true, true)

			Expect(spec.Controller.Login.Endpoints).To(HaveLen(1))
			Expect(spec.Controller.Login.Endpoints[0].Address).To(Equal("login.example.com"))
			Expect(spec.Controller.Login.Endpoints[0].Route).NotTo(BeNil())
			Expect(spec.Controller.Login.Endpoints[0].Route.Enabled).To(BeTrue())
		})

		It("should generate login endpoint with Ingress when Route unavailable", func() {
			spec := &operatorv1alpha1.JumpstarterSpec{BaseDomain: "example.com"}

			ApplyEndpointDefaults(spec, false, true)

			Expect(spec.Controller.Login.Endpoints).To(HaveLen(1))
			Expect(spec.Controller.Login.Endpoints[0].Address).To(Equal("login.example.com"))
			Expect(spec.Controller.Login.Endpoints[0].Ingress).NotTo(BeNil())
			Expect(spec.Controller.Login.Endpoints[0].Ingress.Enabled).To(BeTrue())
		})

		It("should generate login endpoint with ClusterIP when neither Route nor Ingress available", func() {
			spec := &operatorv1alpha1.JumpstarterSpec{BaseDomain: "example.com"}

			ApplyEndpointDefaults(spec, false, false)

			Expect(spec.Controller.Login.Endpoints).To(HaveLen(1))
			Expect(spec.Controller.Login.Endpoints[0].Address).To(Equal("login.example.com"))
			Expect(spec.Controller.Login.Endpoints[0].ClusterIP).NotTo(BeNil())
			Expect(spec.Controller.Login.Endpoints[0].ClusterIP.Enabled).To(BeTrue())
		})
	})

	Context("when endpoints already exist", func() {
		It("should not override existing endpoints", func() {
			spec := &operatorv1alpha1.JumpstarterSpec{
				BaseDomain: "example.com",
				Controller: operatorv1alpha1.ControllerConfig{
					GRPC: operatorv1alpha1.GRPCConfig{
						Endpoints: []operatorv1alpha1.Endpoint{
							{Address: "custom.example.com", ClusterIP: &operatorv1alpha1.ClusterIPConfig{Enabled: true}},
						},
					},
				},
			}

			ApplyEndpointDefaults(spec, true, true)

			Expect(spec.Controller.GRPC.Endpoints).To(HaveLen(1))
			Expect(spec.Controller.GRPC.Endpoints[0].Address).To(Equal("custom.example.com"))
		})

		It("should ensure existing endpoints have a service type enabled", func() {
			spec := &operatorv1alpha1.JumpstarterSpec{
				BaseDomain: "example.com",
				Controller: operatorv1alpha1.ControllerConfig{
					GRPC: operatorv1alpha1.GRPCConfig{
						Endpoints: []operatorv1alpha1.Endpoint{
							{Address: "custom.example.com"}, // No service type
						},
					},
				},
			}

			ApplyEndpointDefaults(spec, true, true)

			// Should auto-select Route since it's available
			Expect(spec.Controller.GRPC.Endpoints[0].Route).NotTo(BeNil())
			Expect(spec.Controller.GRPC.Endpoints[0].Route.Enabled).To(BeTrue())
		})

		It("should not override existing login endpoints", func() {
			spec := &operatorv1alpha1.JumpstarterSpec{
				BaseDomain: "example.com",
				Controller: operatorv1alpha1.ControllerConfig{
					Login: operatorv1alpha1.LoginConfig{
						Endpoints: []operatorv1alpha1.Endpoint{
							{Address: "custom-login.example.com", Ingress: &operatorv1alpha1.IngressConfig{Enabled: true}},
						},
					},
				},
			}

			ApplyEndpointDefaults(spec, true, true)

			Expect(spec.Controller.Login.Endpoints).To(HaveLen(1))
			Expect(spec.Controller.Login.Endpoints[0].Address).To(Equal("custom-login.example.com"))
		})

		It("should ensure existing login endpoints have a service type enabled", func() {
			spec := &operatorv1alpha1.JumpstarterSpec{
				BaseDomain: "example.com",
				Controller: operatorv1alpha1.ControllerConfig{
					Login: operatorv1alpha1.LoginConfig{
						Endpoints: []operatorv1alpha1.Endpoint{
							{Address: "custom-login.example.com"}, // No service type
						},
					},
				},
			}

			ApplyEndpointDefaults(spec, true, true)

			// Should auto-select Route since it's available
			Expect(spec.Controller.Login.Endpoints[0].Route).NotTo(BeNil())
			Expect(spec.Controller.Login.Endpoints[0].Route.Enabled).To(BeTrue())
		})
	})
})

var _ = Describe("ensureEndpointServiceType", func() {
	Context("when endpoint already has a service type enabled", func() {
		It("should not modify the endpoint", func() {
			endpoint := &operatorv1alpha1.Endpoint{
				NodePort: &operatorv1alpha1.NodePortConfig{Enabled: true},
			}

			ensureEndpointServiceType(endpoint, true, true)

			// Should remain NodePort, not changed to Route
			Expect(endpoint.NodePort.Enabled).To(BeTrue())
			Expect(endpoint.Route).To(BeNil())
		})
	})

	Context("when no service type is enabled", func() {
		It("should auto-select Route when available", func() {
			endpoint := &operatorv1alpha1.Endpoint{}

			ensureEndpointServiceType(endpoint, true, true)

			Expect(endpoint.Route).NotTo(BeNil())
			Expect(endpoint.Route.Enabled).To(BeTrue())
		})

		It("should auto-select Ingress when Route unavailable", func() {
			endpoint := &operatorv1alpha1.Endpoint{}

			ensureEndpointServiceType(endpoint, false, true)

			Expect(endpoint.Ingress).NotTo(BeNil())
			Expect(endpoint.Ingress.Enabled).To(BeTrue())
		})

		It("should fallback to ClusterIP when neither available", func() {
			endpoint := &operatorv1alpha1.Endpoint{}

			ensureEndpointServiceType(endpoint, false, false)

			Expect(endpoint.ClusterIP).NotTo(BeNil())
			Expect(endpoint.ClusterIP.Enabled).To(BeTrue())
		})
	})
})
