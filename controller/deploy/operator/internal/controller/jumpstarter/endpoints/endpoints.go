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
	"context"
	"fmt"
	"net"
	"strconv"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/client-go/rest"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	operatorv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/deploy/operator/api/v1alpha1"
	"github.com/jumpstarter-dev/jumpstarter/controller/deploy/operator/internal/utils"
)

// Reconciler provides endpoint reconciliation functionality
type Reconciler struct {
	Client            client.Client
	Scheme            *runtime.Scheme
	IngressAvailable  bool
	RouteAvailable    bool
	DefaultBaseDomain string // Default baseDomain auto-detected from cluster (e.g., OpenShift ingress config)
}

// NewReconciler creates a new endpoint reconciler
func NewReconciler(client client.Client, scheme *runtime.Scheme, config *rest.Config) *Reconciler {
	log := logf.Log.WithName("endpoints-reconciler")

	// Discover API availability at initialization
	ingressAvailable := discoverAPIResource(config, "networking.k8s.io/v1", "Ingress")
	routeAvailable := discoverAPIResource(config, "route.openshift.io/v1", "Route")

	// Attempt to auto-detect default baseDomain on OpenShift clusters
	var defaultBaseDomain string
	if routeAvailable {
		defaultBaseDomain = detectOpenShiftBaseDomain(config)
	}

	log.Info("API discovery completed",
		"ingressAvailable", ingressAvailable,
		"routeAvailable", routeAvailable,
		"defaultBaseDomain", defaultBaseDomain)

	return &Reconciler{
		Client:            client,
		Scheme:            scheme,
		IngressAvailable:  ingressAvailable,
		RouteAvailable:    routeAvailable,
		DefaultBaseDomain: defaultBaseDomain,
	}
}

// ApplyDefaults resolves endpoints using the discovered cluster capabilities
// and validates gRPC addresses and networking methods before reconciliation.
// If baseDomain is not provided in the spec, it will generate one using the pattern
// jumpstarter.$namespace.$clusterDomain (auto-detected from OpenShift cluster config).
func (r *Reconciler) ApplyDefaults(spec *operatorv1alpha1.JumpstarterSpec, namespace string) error {
	if spec.BaseDomain == "" && r.DefaultBaseDomain != "" {
		spec.BaseDomain = fmt.Sprintf("jumpstarter.%s.%s", namespace, r.DefaultBaseDomain)
	}
	ApplyEndpointDefaults(spec, r.RouteAvailable, r.IngressAvailable)
	if err := r.validateGRPC("controller", &spec.Controller.GRPC, spec.Controller.Replicas); err != nil {
		return err
	}
	if err := r.validateGRPC("routers", &spec.Routers.GRPC, spec.Routers.Replicas); err != nil {
		return err
	}
	if t := spec.Telemetry; t != nil && t.Enabled {
		if len(t.GRPC.Endpoints) == 0 && (t.Replicas == nil || *t.Replicas > 0) {
			return fmt.Errorf("telemetry requires spec.telemetry.grpc.endpoints or spec.baseDomain")
		}
		return r.validateGRPC("telemetry", &t.GRPC, t.Replicas)
	}
	return nil
}

// Validate only after domain discovery, before writing certificates or advertising addresses.
func (r *Reconciler) validateGRPC(component string, grpc *operatorv1alpha1.GRPCConfig, replicas *int32) error {
	if replicas != nil && *replicas == 0 {
		return nil
	}
	for i, ep := range grpc.Endpoints {
		ingress := ep.Ingress != nil && ep.Ingress.Enabled
		route := ep.Route != nil && ep.Route.Enabled
		if ep.Address == "" && (i == 0 || ingress || route) {
			return fmt.Errorf("spec.%s.grpc.endpoints[%d] requires an address or spec.baseDomain", component, i)
		}
		if ingress && !r.IngressAvailable {
			return fmt.Errorf("%s endpoint %q enables ingress, but the Ingress API is not available in the cluster", component, ep.Address)
		}
		if route && !r.RouteAvailable {
			return fmt.Errorf("%s endpoint %q enables route, but the Route API is not available in the cluster", component, ep.Address)
		}
	}
	return nil
}

// createOrUpdateService creates or updates a service with proper handling of immutable fields
// and owner references. This is the unified service creation method.
func (r *Reconciler) createOrUpdateService(ctx context.Context, service *corev1.Service, owner metav1.Object) error {
	log := logf.FromContext(ctx)

	existingService := &corev1.Service{}
	existingService.Name = service.Name
	existingService.Namespace = service.Namespace

	op, err := controllerutil.CreateOrUpdate(ctx, r.Client, existingService, func() error {
		// Preserve immutable fields if service already exists
		if existingService.CreationTimestamp.IsZero() {
			// Service is being created, copy all fields from desired service
			existingService.Spec = service.Spec
			existingService.Labels = service.Labels
			existingService.Annotations = service.Annotations
			return controllerutil.SetControllerReference(owner, existingService, r.Scheme)

		} else {
			// Preserve existing NodePorts to prevent "port already allocated" errors
			if service.Spec.Type == corev1.ServiceTypeNodePort || service.Spec.Type == corev1.ServiceTypeLoadBalancer {
				for i := range existingService.Spec.Ports {
					if existingService.Spec.Ports[i].NodePort != 0 && i < len(service.Spec.Ports) && service.Spec.Ports[i].NodePort == 0 {
						service.Spec.Ports[i].NodePort = existingService.Spec.Ports[i].NodePort
					}
				}
			}

			// Update all mutable fields
			if service.Spec.LoadBalancerClass != nil && *service.Spec.LoadBalancerClass != "" {
				existingService.Spec.LoadBalancerClass = service.Spec.LoadBalancerClass
			}
			if service.Spec.ExternalTrafficPolicy != "" {
				existingService.Spec.ExternalTrafficPolicy = service.Spec.ExternalTrafficPolicy
			}

			existingService.Spec.Ports = service.Spec.Ports
			existingService.Spec.Selector = service.Spec.Selector
			existingService.Spec.Type = service.Spec.Type
			existingService.Labels = service.Labels
			existingService.Annotations = service.Annotations
			return controllerutil.SetControllerReference(owner, existingService, r.Scheme)
		}
	})

	if err != nil {
		log.Error(err, "Failed to reconcile service",
			"name", service.Name,
			"namespace", service.Namespace,
			"type", service.Spec.Type)
		return err
	}

	log.Info("Service reconciled",
		"name", service.Name,
		"namespace", service.Namespace,
		"type", service.Spec.Type,
		"selector", service.Spec.Selector,
		"operation", op)

	return nil
}

// ReconcileControllerEndpoint reconciles a controller endpoint service with proper pod selector
// This function creates a separate service for each enabled service type (ClusterIP, NodePort, LoadBalancer)
func (r *Reconciler) ReconcileControllerEndpoint(ctx context.Context, owner metav1.Object, endpoint *operatorv1alpha1.Endpoint, servicePort corev1.ServicePort) error {
	// Controller pods have fixed labels: app=jumpstarter-controller
	// We need to create a service with selector matching those labels
	baseLabels := map[string]string{
		"component":  "controller",
		"app":        "jumpstarter-controller",
		"controller": owner.GetName(),
	}

	// Pod selector for controller pods
	podSelector := map[string]string{
		"app": "jumpstarter-controller",
	}

	return r.ReconcileGRPCEndpoint(ctx, owner, endpoint, servicePort, podSelector, baseLabels)
}

// DefaultGRPCPort is the advertised port when the address omits one.
func DefaultGRPCPort(endpoint *operatorv1alpha1.Endpoint) int32 {
	if lb := endpoint.LoadBalancer; lb != nil && lb.Enabled && lb.Port > 0 {
		return lb.Port
	}
	return 443
}

// grpcLoadBalancerPort resolves the public listener without changing the pod target port.
func grpcLoadBalancerPort(ctx context.Context, endpoint *operatorv1alpha1.Endpoint) (int32, error) {
	_, port, err := net.SplitHostPort(endpoint.Address)
	if err != nil {
		return DefaultGRPCPort(endpoint), nil
	}
	advertised, err := strconv.ParseUint(port, 10, 16)
	if err != nil || advertised == 0 {
		return 0, fmt.Errorf("gRPC endpoint %q requires a numeric port between 1 and 65535", endpoint.Address)
	}
	if listener := endpoint.LoadBalancer.Port; listener > 0 {
		if listener != int32(advertised) {
			logf.FromContext(ctx).Info("Advertised gRPC port differs from the LoadBalancer listener. Verify external port forwarding",
				"warning", "LoadBalancerPortMismatch", "address", endpoint.Address, "loadBalancerPort", listener)
		}
		return listener, nil
	}
	return int32(advertised), nil
}

// ReconcileGRPCEndpoint exposes a TLS gRPC backend using the configured networking methods.
// Only servicePort is exposed; other ports on the selected pods remain internal.
func (r *Reconciler) ReconcileGRPCEndpoint(ctx context.Context, owner metav1.Object, endpoint *operatorv1alpha1.Endpoint,
	servicePort corev1.ServicePort, podSelector, baseLabels map[string]string) error {
	// Create a service for each enabled service type
	// This allows multiple service types to coexist for the same endpoint
	// Note: ClusterIP uses no suffix (most common for in-cluster communication)
	//       LoadBalancer uses "-lb" suffix, NodePort uses "-np" suffix

	// Ingress resource (uses ClusterIP service)
	if endpoint.Ingress != nil && endpoint.Ingress.Enabled {
		serviceName := servicePort.Name
		// Create the Ingress resource pointing to the ClusterIP service
		if err := r.createIngressForEndpoint(ctx, owner, serviceName, servicePort.Port, endpoint, baseLabels); err != nil {
			return err
		}
	}

	// Route resource (uses ClusterIP service)
	if endpoint.Route != nil && endpoint.Route.Enabled {
		serviceName := servicePort.Name
		// Create the Route resource pointing to the ClusterIP service
		if err := r.createRouteForEndpoint(ctx, owner, serviceName, servicePort.Port, endpoint, baseLabels); err != nil {
			return err
		}
	}

	// LoadBalancer service
	if endpoint.LoadBalancer != nil && endpoint.LoadBalancer.Enabled {
		port, err := grpcLoadBalancerPort(ctx, endpoint)
		if err != nil {
			return err
		}
		lbPort := servicePort
		lbPort.Port = port
		if err := r.createService(ctx, owner, lbPort, "-lb", corev1.ServiceTypeLoadBalancer,
			podSelector, baseLabels, endpoint.LoadBalancer.Annotations, endpoint.LoadBalancer.Labels); err != nil {
			return err
		}
	}

	// NodePort service
	if endpoint.NodePort != nil && endpoint.NodePort.Enabled {
		// Copy servicePort and set NodePort if specified
		nodePortServicePort := servicePort
		nodePortServicePort.NodePort = endpoint.NodePort.Port
		if err := r.createService(ctx, owner, nodePortServicePort, "-np", corev1.ServiceTypeNodePort,
			podSelector, baseLabels, endpoint.NodePort.Annotations, endpoint.NodePort.Labels); err != nil {
			return err
		}
	}

	// ClusterIP service (no suffix for cleaner in-cluster service names)
	// Create ClusterIP if explicitly enabled OR if Ingress/Route need it
	if needsClusterIPService(endpoint) {
		// Merge annotations and labels from ClusterIP config if present
		var annotations, labels map[string]string
		if endpoint.ClusterIP != nil {
			annotations = endpoint.ClusterIP.Annotations
			labels = endpoint.ClusterIP.Labels
		}
		if err := r.createService(ctx, owner, servicePort, "", corev1.ServiceTypeClusterIP,
			podSelector, baseLabels, annotations, labels); err != nil {
			return err
		}
	}

	return nil
}

// ReconcileRouterReplicaEndpoint reconciles service, ingress, and route for a specific router replica endpoint
// This function creates a separate service for each enabled service type (ClusterIP, NodePort, LoadBalancer)
func (r *Reconciler) ReconcileRouterReplicaEndpoint(ctx context.Context, owner metav1.Object, replicaIndex int32, endpointIdx int, endpoint *operatorv1alpha1.Endpoint, servicePort corev1.ServicePort) error {
	// IMPORTANT: The pod selector must match the actual pod labels
	// Router pods have label: app: jumpstarter-router-0 (for replica 0)
	baseAppLabel := fmt.Sprintf("%s-router-%d", owner.GetName(), replicaIndex)

	baseLabels := map[string]string{
		"component":    "router",
		"router":       owner.GetName(),
		"router-index": fmt.Sprintf("%d", replicaIndex),
		"endpoint-idx": fmt.Sprintf("%d", endpointIdx),
	}

	// Pod selector - this MUST match the deployment's pod template labels
	podSelector := map[string]string{
		"app": baseAppLabel, // e.g., "jumpstarter-router-0"
	}

	return r.ReconcileGRPCEndpoint(ctx, owner, endpoint, servicePort, podSelector, baseLabels)
}

// ServiceSuffixes returns the name suffixes of the Services created for endpoint: "" for ClusterIP,
// "-lb" for LoadBalancer and "-np" for NodePort.
func ServiceSuffixes(endpoint *operatorv1alpha1.Endpoint) []string {
	var suffixes []string
	if needsClusterIPService(endpoint) {
		suffixes = append(suffixes, "")
	}
	if endpoint.LoadBalancer != nil && endpoint.LoadBalancer.Enabled {
		suffixes = append(suffixes, "-lb")
	}
	if endpoint.NodePort != nil && endpoint.NodePort.Enabled {
		suffixes = append(suffixes, "-np")
	}
	return suffixes
}

// needsClusterIPService reports whether endpoint gets a ClusterIP Service:
// when it is enabled explicitly, or for an Ingress or Route to point at.
func needsClusterIPService(endpoint *operatorv1alpha1.Endpoint) bool {
	return (endpoint.ClusterIP != nil && endpoint.ClusterIP.Enabled) ||
		(endpoint.Ingress != nil && endpoint.Ingress.Enabled) ||
		(endpoint.Route != nil && endpoint.Route.Enabled)
}

// ReconcileLoginEndpoint reconciles a login endpoint with edge TLS termination.
// Unlike gRPC endpoints that use TLS passthrough, login endpoints use edge termination
// where TLS is terminated at the Route/Ingress level.
// certManagerEnabled indicates if cert-manager integration is enabled for default TLS secret naming.
// loginTLS provides optional explicit TLS secret configuration.
func (r *Reconciler) ReconcileLoginEndpoint(ctx context.Context, owner metav1.Object, endpoint *operatorv1alpha1.Endpoint, servicePort corev1.ServicePort,
	certManagerEnabled bool, loginTLS *operatorv1alpha1.LoginTLSConfig) error {
	// Controller pods have fixed labels: app=jumpstarter-controller
	baseLabels := map[string]string{
		"component":  "login",
		"app":        "jumpstarter-controller",
		"controller": owner.GetName(),
	}

	// Pod selector for controller pods (login service runs in the same pod)
	podSelector := map[string]string{
		"app": "jumpstarter-controller",
	}

	// Determine TLS secret name from configuration
	var tlsSecretName string
	if loginTLS != nil && loginTLS.SecretName != "" {
		tlsSecretName = loginTLS.SecretName
	}

	// Ingress resource with edge TLS termination (uses ClusterIP service)
	if endpoint.Ingress != nil && endpoint.Ingress.Enabled {
		serviceName := servicePort.Name
		if err := r.createIngressForLoginEndpoint(ctx, owner, serviceName, servicePort.Port, endpoint, baseLabels, certManagerEnabled, tlsSecretName); err != nil {
			return err
		}
	}

	// Route resource with edge TLS termination (uses ClusterIP service)
	if endpoint.Route != nil && endpoint.Route.Enabled {
		serviceName := servicePort.Name
		if err := r.createRouteForLoginEndpoint(ctx, owner, serviceName, servicePort.Port, endpoint, baseLabels, tlsSecretName); err != nil {
			return err
		}
	}

	// LoadBalancer service
	if endpoint.LoadBalancer != nil && endpoint.LoadBalancer.Enabled {
		if err := r.createService(ctx, owner, servicePort, "-lb", corev1.ServiceTypeLoadBalancer,
			podSelector, baseLabels, endpoint.LoadBalancer.Annotations, endpoint.LoadBalancer.Labels); err != nil {
			return err
		}
	}

	// NodePort service
	if endpoint.NodePort != nil && endpoint.NodePort.Enabled {
		// Copy servicePort and set NodePort if specified
		nodePortServicePort := servicePort
		if endpoint.NodePort.Port > 0 {
			nodePortServicePort.NodePort = endpoint.NodePort.Port
		}
		if err := r.createService(ctx, owner, nodePortServicePort, "-np", corev1.ServiceTypeNodePort,
			podSelector, baseLabels, endpoint.NodePort.Annotations, endpoint.NodePort.Labels); err != nil {
			return err
		}
	}

	// ClusterIP service (no suffix for cleaner in-cluster service names)
	// Create ClusterIP if explicitly enabled OR if Ingress/Route need it
	if (endpoint.ClusterIP != nil && endpoint.ClusterIP.Enabled) ||
		(endpoint.Ingress != nil && endpoint.Ingress.Enabled) ||
		(endpoint.Route != nil && endpoint.Route.Enabled) {
		var annotations, labels map[string]string
		if endpoint.ClusterIP != nil {
			annotations = endpoint.ClusterIP.Annotations
			labels = endpoint.ClusterIP.Labels
		}
		if err := r.createService(ctx, owner, servicePort, "", corev1.ServiceTypeClusterIP,
			podSelector, baseLabels, annotations, labels); err != nil {
			return err
		}
	}

	return nil
}

// createService creates or updates a single service with the specified type and suffix
// This is the unified service creation method that uses createOrUpdateService internally
func (r *Reconciler) createService(ctx context.Context, owner metav1.Object, servicePort corev1.ServicePort,
	nameSuffix string, serviceType corev1.ServiceType, podSelector map[string]string,
	baseLabels map[string]string, annotations map[string]string, extraLabels map[string]string) error {

	// Build service name with suffix to avoid conflicts
	serviceName := servicePort.Name + nameSuffix

	// Merge labels (extra labels take precedence)
	serviceLabels := utils.MergeMaps(baseLabels, extraLabels)

	// Ensure annotations map is initialized
	if annotations == nil {
		annotations = make(map[string]string)
	}

	service := &corev1.Service{
		ObjectMeta: metav1.ObjectMeta{
			Name:        serviceName,
			Namespace:   owner.GetNamespace(),
			Labels:      serviceLabels,
			Annotations: annotations,
		},
		Spec: corev1.ServiceSpec{
			Selector: podSelector, // Use the provided pod selector map
			Ports:    []corev1.ServicePort{servicePort},
			Type:     serviceType,
		},
	}

	return r.createOrUpdateService(ctx, service, owner)
}
