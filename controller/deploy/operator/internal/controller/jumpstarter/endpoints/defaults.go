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
	"fmt"
	"net"
	"strconv"
	"strings"

	operatorv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/deploy/operator/api/v1alpha1"
)

// ensureEndpointServiceType ensures an endpoint has a service type enabled.
// If no service type is enabled, it auto-selects Route (if available), Ingress (if available),
// or ClusterIP as a fallback.
func ensureEndpointServiceType(endpoint *operatorv1alpha1.Endpoint, routeAvailable, ingressAvailable bool) {
	// Skip if any service type is already enabled
	if (endpoint.Route != nil && endpoint.Route.Enabled) ||
		(endpoint.Ingress != nil && endpoint.Ingress.Enabled) ||
		(endpoint.LoadBalancer != nil && endpoint.LoadBalancer.Enabled) ||
		(endpoint.NodePort != nil && endpoint.NodePort.Enabled) ||
		(endpoint.ClusterIP != nil && endpoint.ClusterIP.Enabled) {
		return
	}

	// Auto-select based on cluster capabilities, fallback to ClusterIP
	if routeAvailable {
		endpoint.Route = &operatorv1alpha1.RouteConfig{Enabled: true}
	} else if ingressAvailable {
		endpoint.Ingress = &operatorv1alpha1.IngressConfig{Enabled: true}
	} else {
		endpoint.ClusterIP = &operatorv1alpha1.ClusterIPConfig{Enabled: true}
	}
}

// SubstituteReplica expands a router's address template for one replica.
func SubstituteReplica(address string, replicaIndex int32) string {
	return strings.ReplaceAll(address, "$(replica)", strconv.Itoa(int(replicaIndex)))
}

// ApplyEndpointDefaults resolves addresses before certificate generation and discovery.
func ApplyEndpointDefaults(spec *operatorv1alpha1.JumpstarterSpec, routeAvailable, ingressAvailable bool) {
	applyGRPCDefaults := func(grpc *operatorv1alpha1.GRPCConfig, hostTemplate string) {
		if len(grpc.Endpoints) == 0 && spec.BaseDomain != "" {
			grpc.Endpoints = []operatorv1alpha1.Endpoint{{}}
		}
		for i := range grpc.Endpoints {
			ep := &grpc.Endpoints[i]
			if ep.Address == "" && spec.BaseDomain != "" {
				// Index unnamed endpoints for every service. Routers expand
				// $(replica) later, e.g. router-$(replica)-1 becomes router-2-1.
				label := hostTemplate
				if i > 0 {
					label = fmt.Sprintf("%s-%d", hostTemplate, i)
				}
				ep.Address = label + "." + spec.BaseDomain
			}
			// All replicas share the networking method. Check replica zero
			// for IP templates such as 192.0.2.$(replica) without mutating them.
			isIP := net.ParseIP(ExtractHostname(SubstituteReplica(ep.Address, 0))) != nil
			ensureEndpointServiceType(ep, routeAvailable && !isIP, ingressAvailable && !isIP)
		}
	}

	applyGRPCDefaults(&spec.Controller.GRPC, "grpc")
	applyGRPCDefaults(&spec.Routers.GRPC, "router-$(replica)")
	if spec.Telemetry != nil && spec.Telemetry.Enabled {
		applyGRPCDefaults(&spec.Telemetry.GRPC, "telemetry")
	}

	if spec.BaseDomain == "" {
		return
	}

	// Generate default login endpoint if none specified
	// Login endpoints use edge TLS termination (not passthrough like gRPC)
	if len(spec.Controller.Login.Endpoints) == 0 {
		endpoint := operatorv1alpha1.Endpoint{
			Address: fmt.Sprintf("login.%s", spec.BaseDomain),
		}
		ensureEndpointServiceType(&endpoint, routeAvailable, ingressAvailable)
		spec.Controller.Login.Endpoints = []operatorv1alpha1.Endpoint{endpoint}
	} else {
		// Ensure existing login endpoints have a service type enabled
		for i := range spec.Controller.Login.Endpoints {
			ensureEndpointServiceType(&spec.Controller.Login.Endpoints[i], routeAvailable, ingressAvailable)
		}
	}
}
