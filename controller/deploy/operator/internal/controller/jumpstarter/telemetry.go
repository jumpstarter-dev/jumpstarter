/*
Copyright 2026 by the Jumpstarter Authors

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
	"fmt"
	"net"
	"strconv"
	"strings"
	"time"

	certmanagerv1 "github.com/cert-manager/cert-manager/pkg/apis/certmanager/v1"
	routev1 "github.com/openshift/api/route/v1"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	"k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/util/intstr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	logf "sigs.k8s.io/controller-runtime/pkg/log"

	operatorv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/deploy/operator/api/v1alpha1"
	"github.com/jumpstarter-dev/jumpstarter/controller/deploy/operator/internal/controller/jumpstarter/endpoints"
)

const (
	telemetryPort              = 9093
	telemetryMetricsPort       = 8080
	telemetryCertSuffix        = "-telemetry-tls"
	telemetryServiceName       = "jumpstarter-telemetry"
	telemetryComponentApp      = "jumpstarter-telemetry"
	telemetrySASuffix          = "-telemetry"
	grpcPortName               = "grpc"
	metricsPortName            = "metrics"
	telemetryCARequeueInterval = 30 * time.Second
)

// JEP-0013 default allowlists used when spec.telemetry.metrics omits a field.
var (
	defaultTelemetryDriverTypeEnum = []string{"power", "storage", "network", "serial", "console", "video", "composite"}
	defaultTelemetryExemplarKeys   = []string{"client", "lease_id"}
	defaultTelemetryScrapeTimeout  = 7 * time.Second
	defaultTelemetryLokiQueueDepth = int32(10000)
	lokiCAMountPath                = "/loki-ca"
	lokiCAFilePath                 = "/loki-ca/ca.crt"
	lokiCAVolumeName               = "loki-ca"
	lokiSecretHashAnnotation       = "jumpstarter.dev/loki-secret-sha256"
	lokiCAHashAnnotation           = "jumpstarter.dev/loki-ca-secret-sha256"
)

// reconcileTelemetryDeploymentStage reconciles only the telemetry Deployment (and cleanup).
// It is called from the Deployment stage of the reconcile loop, before Services.
// Certificate reconciliation is handled in certificates.go alongside other certs.
func (r *JumpstarterReconciler) reconcileTelemetryDeploymentStage(ctx context.Context, jumpstarter *operatorv1alpha1.Jumpstarter) error {
	if jumpstarter.Spec.Telemetry == nil || !jumpstarter.Spec.Telemetry.Enabled {
		return r.cleanupTelemetry(ctx, jumpstarter)
	}

	if err := r.reconcileTelemetryServiceAccount(ctx, jumpstarter); err != nil {
		return fmt.Errorf("failed to reconcile telemetry service account: %w", err)
	}

	if err := r.reconcileTelemetryDeployment(ctx, jumpstarter); err != nil {
		return fmt.Errorf("failed to reconcile telemetry deployment: %w", err)
	}

	return nil
}

// reconcileTelemetryServiceAccount creates a dedicated, no-RBAC ServiceAccount for
// the telemetry pod. The telemetry binary has no need for Kubernetes API access;
// giving it the controller-manager SA would grant it far more privilege than required.
func (r *JumpstarterReconciler) reconcileTelemetryServiceAccount(ctx context.Context, jumpstarter *operatorv1alpha1.Jumpstarter) error {
	log := logf.FromContext(ctx)
	saName := jumpstarter.Name + telemetrySASuffix

	desired := &corev1.ServiceAccount{
		ObjectMeta: metav1.ObjectMeta{
			Name:      saName,
			Namespace: jumpstarter.Namespace,
			Labels:    telemetryLabels(jumpstarter),
		},
	}

	existing := &corev1.ServiceAccount{}
	existing.Name = saName
	existing.Namespace = jumpstarter.Namespace

	op, err := controllerutil.CreateOrUpdate(ctx, r.Client, existing, func() error {
		existing.Labels = desired.Labels
		return controllerutil.SetControllerReference(jumpstarter, existing, r.Scheme)
	})
	if err != nil {
		return err
	}

	log.V(1).Info("Telemetry ServiceAccount reconciled", "name", saName, "operation", op)
	return nil
}

// prepareTelemetryEndpoint checks cluster support and matches the LoadBalancer
// port to the advertised address before reconciling the shared gRPC resources.
func (r *JumpstarterReconciler) prepareTelemetryEndpoint(endpoint *operatorv1alpha1.Endpoint) error {
	if endpoint.Ingress != nil && endpoint.Ingress.Enabled && !r.EndpointReconciler.IngressAvailable {
		return fmt.Errorf("telemetry endpoint %q enables ingress, but the Ingress API is not available in the cluster", endpoint.Address)
	}
	if endpoint.Route != nil && endpoint.Route.Enabled && !r.EndpointReconciler.RouteAvailable {
		return fmt.Errorf("telemetry endpoint %q enables route, but the Route API is not available in the cluster", endpoint.Address)
	}
	if endpoint.LoadBalancer == nil || !endpoint.LoadBalancer.Enabled || endpoint.LoadBalancer.Port > 0 {
		return nil
	}

	// The endpoint is a local copy, but its LoadBalancer still points into the CR.
	lb := *endpoint.LoadBalancer
	lb.Port = 443
	if _, port, err := net.SplitHostPort(endpoint.Address); err == nil {
		p, err := strconv.Atoi(port)
		if err != nil || p < 1 || p > 65535 {
			return fmt.Errorf("telemetry endpoint %q requires a numeric port between 1 and 65535", endpoint.Address)
		}
		lb.Port = int32(p)
	}
	endpoint.LoadBalancer = &lb
	return nil
}

// reconcileTelemetryServiceStage reconciles internal scraping and gRPC exposure.
// It is called from the Services/networking stage of the reconcile loop.
func (r *JumpstarterReconciler) reconcileTelemetryServiceStage(ctx context.Context, jumpstarter *operatorv1alpha1.Jumpstarter) error {
	if jumpstarter.Spec.Telemetry == nil || !jumpstarter.Spec.Telemetry.Enabled {
		if err := r.cleanupTelemetryService(ctx, jumpstarter); err != nil {
			return err
		}
		return r.cleanupTelemetryEndpoints(ctx, jumpstarter, nil)
	}

	if err := r.prepareNodePorts(ctx, jumpstarter); err != nil {
		return err
	}
	if err := r.reconcileTelemetryService(ctx, jumpstarter); err != nil {
		return fmt.Errorf("failed to reconcile telemetry service: %w", err)
	}

	wanted := make(map[string]bool)
	for i, endpoint := range jumpstarter.Spec.Telemetry.GRPC.Endpoints {
		name := fmt.Sprintf("%s-grpc-%d", telemetryServiceName, i)
		port := corev1.ServicePort{
			Name:       name,
			Port:       telemetryPort,
			TargetPort: intstr.FromInt(telemetryPort),
			Protocol:   corev1.ProtocolTCP,
		}
		if err := r.prepareTelemetryEndpoint(&endpoint); err != nil {
			return err
		}
		labels := telemetryLabels(jumpstarter)
		if err := r.EndpointReconciler.ReconcileGRPCEndpoint(ctx, jumpstarter, &endpoint, port, labels, labels); err != nil {
			return err
		}
		for _, suffix := range endpoints.ServiceSuffixes(&endpoint) {
			wanted[name+suffix] = true
		}
		if endpoint.Ingress != nil && endpoint.Ingress.Enabled {
			wanted[name+"-ing"] = true
		}
		if endpoint.Route != nil && endpoint.Route.Enabled {
			wanted[name+"-route"] = true
		}
	}
	return r.cleanupTelemetryEndpoints(ctx, jumpstarter, wanted)
}

// cleanupTelemetryEndpoints removes exposure resources no longer requested by the CR.
// Match names and ownership rather than labels, which endpoint configuration can override.
func (r *JumpstarterReconciler) cleanupTelemetryEndpoints(ctx context.Context, js *operatorv1alpha1.Jumpstarter, wanted map[string]bool) error {
	lists := []client.ObjectList{&corev1.ServiceList{}}
	if r.EndpointReconciler.IngressAvailable {
		lists = append(lists, &networkingv1.IngressList{})
	}
	if r.EndpointReconciler.RouteAvailable {
		lists = append(lists, &routev1.RouteList{})
	}
	for _, list := range lists {
		if err := r.List(ctx, list, client.InNamespace(js.Namespace)); err != nil {
			return err
		}
		items, err := meta.ExtractList(list)
		if err != nil {
			return err
		}
		for _, item := range items {
			obj := item.(client.Object)
			if strings.HasPrefix(obj.GetName(), telemetryServiceName+"-grpc-") &&
				metav1.IsControlledBy(obj, js) && !wanted[obj.GetName()] {
				if err := r.Delete(ctx, obj); err != nil && !errors.IsNotFound(err) {
					return err
				}
			}
		}
	}
	return nil
}

// cleanupTelemetryService removes only the telemetry Service when telemetry is disabled.
// This provides symmetric cleanup so the Service isn't orphaned if the reconcile loop
// order changes (e.g. services reconciled before deployments).
func (r *JumpstarterReconciler) cleanupTelemetryService(ctx context.Context, jumpstarter *operatorv1alpha1.Jumpstarter) error {
	log := logf.FromContext(ctx)

	svc := &corev1.Service{}
	svc.Name = telemetryServiceName
	svc.Namespace = jumpstarter.Namespace
	if err := r.Delete(ctx, svc); err != nil && !errors.IsNotFound(err) {
		return fmt.Errorf("failed to delete telemetry service: %w", err)
	} else if err == nil {
		log.Info("Deleted telemetry service", "name", telemetryServiceName)
	}

	return nil
}

// telemetryTLSSecretName returns the TLS secret name for telemetry.
// Returns the cert-manager managed secret if enabled, otherwise the manual CertSecret.
// An empty string means no TLS secret is configured.
func telemetryTLSSecretName(jumpstarter *operatorv1alpha1.Jumpstarter) string {
	if jumpstarter.Spec.CertManager.Enabled {
		return GetTelemetryCertSecretName(jumpstarter)
	}
	if jumpstarter.Spec.Telemetry != nil {
		return jumpstarter.Spec.Telemetry.GRPC.TLS.CertSecret
	}
	return ""
}

// getTelemetryTLSSecretHash resolves the telemetry TLS secret name and returns its data hash.
// This ensures that when cert-manager renews a certificate (or a manual secret changes),
// the hash changes and triggers a rolling restart so the pod picks up the new cert.
func (r *JumpstarterReconciler) getTelemetryTLSSecretHash(ctx context.Context, jumpstarter *operatorv1alpha1.Jumpstarter) (string, error) {
	tlsSecretName := telemetryTLSSecretName(jumpstarter)
	return r.getTLSSecretHash(ctx, jumpstarter.Namespace, tlsSecretName)
}

// reconcileTelemetryDeployment creates or updates the telemetry Deployment.
func (r *JumpstarterReconciler) reconcileTelemetryDeployment(ctx context.Context, jumpstarter *operatorv1alpha1.Jumpstarter) error {
	log := logf.FromContext(ctx)

	tlsSecretHash, err := r.getTelemetryTLSSecretHash(ctx, jumpstarter)
	if err != nil && !suspendedWithoutTLSSecret(telemetryReplicas(jumpstarter.Spec.Telemetry), err) {
		return r.waitForTLSSecret(ctx, jumpstarter, "telemetry", err)
	}

	lokiPod, err := r.telemetryLokiPodPlan(ctx, jumpstarter)
	if err != nil {
		log.Error(err, "Failed to read Loki secrets")
		return err
	}

	desiredDeployment := createTelemetryDeployment(jumpstarter, tlsSecretHash, lokiPod)

	existingDeployment := &appsv1.Deployment{}
	existingDeployment.Name = desiredDeployment.Name
	existingDeployment.Namespace = desiredDeployment.Namespace

	op, err := controllerutil.CreateOrUpdate(ctx, r.Client, existingDeployment, func() error {
		if existingDeployment.CreationTimestamp.IsZero() {
			existingDeployment.Labels = desiredDeployment.Labels
			existingDeployment.Annotations = desiredDeployment.Annotations
			existingDeployment.Spec = desiredDeployment.Spec
			return controllerutil.SetControllerReference(jumpstarter, existingDeployment, r.Scheme)
		}

		desiredDeployment.Spec.Template.Spec.DeprecatedServiceAccount = existingDeployment.Spec.Template.Spec.DeprecatedServiceAccount
		desiredDeployment.Spec.Template.Spec.SchedulerName = existingDeployment.Spec.Template.Spec.SchedulerName

		if !deploymentNeedsUpdate(existingDeployment, desiredDeployment) {
			log.V(1).Info("Telemetry deployment is up to date", "name", existingDeployment.Name)
			// Always ensure owner reference is set even if no other updates needed
			return controllerutil.SetControllerReference(jumpstarter, existingDeployment, r.Scheme)
		}

		diff, diffErr := generateDiff(existingDeployment, desiredDeployment)
		if diffErr != nil {
			log.V(1).Info("Failed to generate deployment diff", "error", diffErr)
		} else if diff != "" {
			log.V(1).Info("Telemetry deployment differences detected",
				"name", existingDeployment.Name,
				"namespace", existingDeployment.Namespace,
				"diff", diff)
		}

		existingDeployment.Labels = desiredDeployment.Labels
		existingDeployment.Annotations = desiredDeployment.Annotations
		existingDeployment.Spec.Replicas = desiredDeployment.Spec.Replicas
		existingDeployment.Spec.Selector = desiredDeployment.Spec.Selector
		existingDeployment.Spec.Template = desiredDeployment.Spec.Template
		return controllerutil.SetControllerReference(jumpstarter, existingDeployment, r.Scheme)
	})

	if err != nil {
		log.Error(err, "Failed to reconcile telemetry deployment",
			"name", desiredDeployment.Name, "namespace", desiredDeployment.Namespace)
		return err
	}

	switch op {
	case controllerutil.OperationResultNone:
		log.V(1).Info("Telemetry deployment is up to date",
			"name", existingDeployment.Name, "namespace", existingDeployment.Namespace)
	default:
		log.Info("Telemetry deployment reconciled",
			"name", existingDeployment.Name, "namespace", existingDeployment.Namespace, "operation", op)
	}

	switch op {
	case controllerutil.OperationResultCreated:
		r.emitEventf(jumpstarter, existingDeployment, corev1.EventTypeNormal, "TelemetryDeploymentCreated", "CreateDeployment",
			"Telemetry deployment created: name=%s namespace=%s",
			existingDeployment.Name, existingDeployment.Namespace)
	case controllerutil.OperationResultUpdated:
		r.emitEventf(jumpstarter, existingDeployment, corev1.EventTypeNormal, "TelemetryDeploymentUpdated", "UpdateDeployment",
			"Telemetry deployment updated: name=%s namespace=%s",
			existingDeployment.Name, existingDeployment.Namespace)
	}
	if lokiPod.disablePush && op != controllerutil.OperationResultNone {
		r.emitEventf(jumpstarter, nil, corev1.EventTypeWarning, "LokiCredentialsMissing", "ConfigureTelemetry", "%s", lokiPod.disableReason)
	}

	return nil
}

// reconcileTelemetryService creates or updates the telemetry ClusterIP Service.
func (r *JumpstarterReconciler) reconcileTelemetryService(ctx context.Context, jumpstarter *operatorv1alpha1.Jumpstarter) error {
	log := logf.FromContext(ctx)

	labels := telemetryLabels(jumpstarter)
	desiredService := &corev1.Service{
		ObjectMeta: metav1.ObjectMeta{
			Name:      telemetryServiceName,
			Namespace: jumpstarter.Namespace,
			Labels:    labels,
		},
		Spec: corev1.ServiceSpec{
			Type:     corev1.ServiceTypeClusterIP,
			Selector: labels,
			Ports: []corev1.ServicePort{
				{
					Name:       grpcPortName,
					Port:       int32(telemetryPort),
					TargetPort: intstr.FromInt(telemetryPort),
					Protocol:   corev1.ProtocolTCP,
				},
				{
					Name:       metricsPortName,
					Port:       int32(telemetryMetricsPort),
					TargetPort: intstr.FromInt(telemetryMetricsPort),
					Protocol:   corev1.ProtocolTCP,
				},
			},
		},
	}

	existingService := &corev1.Service{}
	existingService.Name = desiredService.Name
	existingService.Namespace = desiredService.Namespace

	op, err := controllerutil.CreateOrUpdate(ctx, r.Client, existingService, func() error {
		existingService.Labels = desiredService.Labels
		existingService.Spec.Type = desiredService.Spec.Type
		existingService.Spec.Selector = desiredService.Spec.Selector
		existingService.Spec.Ports = desiredService.Spec.Ports
		return controllerutil.SetControllerReference(jumpstarter, existingService, r.Scheme)
	})

	if err != nil {
		log.Error(err, "Failed to reconcile telemetry service", "name", desiredService.Name)
		return err
	}

	switch op {
	case controllerutil.OperationResultNone:
		log.V(1).Info("Telemetry service is up to date",
			"name", existingService.Name, "namespace", existingService.Namespace)
	case controllerutil.OperationResultCreated:
		log.Info("Telemetry service reconciled",
			"name", existingService.Name, "namespace", existingService.Namespace, "operation", op)
		r.emitEventf(jumpstarter, existingService, corev1.EventTypeNormal, "TelemetryServiceCreated", "CreateService",
			"Telemetry service created: name=%s namespace=%s",
			existingService.Name, existingService.Namespace)
	case controllerutil.OperationResultUpdated:
		log.Info("Telemetry service reconciled",
			"name", existingService.Name, "namespace", existingService.Namespace, "operation", op)
		r.emitEventf(jumpstarter, existingService, corev1.EventTypeNormal, "TelemetryServiceUpdated", "UpdateService",
			"Telemetry service updated: name=%s namespace=%s",
			existingService.Name, existingService.Namespace)
	}

	return nil
}

// telemetryContainerArgs returns gRPC and HTTP flags for the telemetry binary.
func telemetryContainerArgs(t *operatorv1alpha1.TelemetryConfig) []string {
	timeout := defaultTelemetryScrapeTimeout
	if t.Metrics.ScrapeTimeout != nil && t.Metrics.ScrapeTimeout.Duration > 0 {
		timeout = t.Metrics.ScrapeTimeout.Duration
	}
	enum := t.Metrics.DriverTypeEnum
	if len(enum) == 0 {
		enum = defaultTelemetryDriverTypeEnum
	}
	keys := t.Metrics.ExemplarKeys
	if len(keys) == 0 {
		keys = defaultTelemetryExemplarKeys
	}
	args := []string{
		fmt.Sprintf("-grpc-bind=:%d", telemetryPort),
		fmt.Sprintf("-metrics-bind-address=:%d", telemetryMetricsPort),
		fmt.Sprintf("-scrape-timeout=%s", timeout),
		fmt.Sprintf("-driver-type-enum=%s", strings.Join(enum, ",")),
		fmt.Sprintf("-exemplar-keys=%s", strings.Join(keys, ",")),
	}
	if t.Loki.URL != "" {
		args = append(args, fmt.Sprintf("-loki-url=%s", t.Loki.URL))
		depth := t.Backpressure.QueueDepth
		if depth <= 0 {
			depth = defaultTelemetryLokiQueueDepth
		}
		args = append(args, fmt.Sprintf("-loki-queue-depth=%d", depth))
		if t.Loki.TLS.InsecureSkipVerify {
			args = append(args, "-loki-insecure-skip-verify=true")
		}
		if t.Loki.TLS.CASecretRef != "" {
			args = append(args, fmt.Sprintf("-loki-ca-file=%s", lokiCAFilePath))
		}
	}
	return args
}

func lokiReferencedSecretKeys(js *operatorv1alpha1.Jumpstarter) []string {
	if js.Spec.Telemetry == nil || !js.Spec.Telemetry.Enabled {
		return nil
	}
	var keys []string
	if s := js.Spec.Telemetry.Loki.SecretRef; s != "" {
		keys = append(keys, js.Namespace+"/"+s)
	}
	if s := js.Spec.Telemetry.Loki.TLS.CASecretRef; s != "" {
		keys = append(keys, js.Namespace+"/"+s)
	}
	return keys
}

func lokiSecretHasCredentials(secret *corev1.Secret) bool {
	if secret == nil {
		return false
	}
	for _, key := range []string{"token", "username", "password"} {
		if len(secret.Data[key]) > 0 {
			return true
		}
	}
	return false
}

func (r *JumpstarterReconciler) getSecret(ctx context.Context, namespace, name string) (*corev1.Secret, error) {
	if name == "" {
		return nil, nil
	}
	var secret corev1.Secret
	if err := r.Get(ctx, client.ObjectKey{Namespace: namespace, Name: name}, &secret); err != nil {
		if errors.IsNotFound(err) {
			return nil, nil
		}
		return nil, fmt.Errorf("failed to get secret %s/%s: %w", namespace, name, err)
	}
	return &secret, nil
}

func (r *JumpstarterReconciler) telemetryLokiPodPlan(ctx context.Context, js *operatorv1alpha1.Jumpstarter) (telemetryLokiPod, error) {
	var plan telemetryLokiPod
	if js.Spec.Telemetry == nil {
		return plan, nil
	}
	t := js.Spec.Telemetry
	if t.Loki.SecretRef != "" {
		secret, err := r.getSecret(ctx, js.Namespace, t.Loki.SecretRef)
		if err != nil {
			return plan, err
		}
		if secret == nil {
			if t.Loki.URL != "" {
				plan.disablePush = true
				plan.disableReason = fmt.Sprintf("Loki push disabled: secret %s/%s not found", js.Namespace, t.Loki.SecretRef)
			}
		} else {
			plan.credentialHash = secretDataHash(secret)
			if !lokiSecretHasCredentials(secret) && t.Loki.URL != "" {
				plan.disablePush = true
				plan.disableReason = fmt.Sprintf(
					"Loki push disabled: secret %s/%s has no token, username, or password",
					js.Namespace, t.Loki.SecretRef,
				)
			}
		}
	}
	if t.Loki.TLS.CASecretRef != "" {
		secret, err := r.getSecret(ctx, js.Namespace, t.Loki.TLS.CASecretRef)
		if err != nil {
			return plan, err
		}
		if secret != nil {
			plan.caHash = secretDataHash(secret)
		} else if t.Loki.URL != "" && !plan.disablePush {
			plan.disablePush = true
			plan.disableReason = fmt.Sprintf("Loki push disabled: secret %s/%s not found", js.Namespace, t.Loki.TLS.CASecretRef)
		}
	}
	return plan, nil
}

func telemetryPodAnnotations(tlsSecretHash string, loki telemetryLokiPod) map[string]string {
	annotations := map[string]string{}
	if tlsSecretHash != "" {
		annotations["jumpstarter.dev/tls-secret-sha256"] = tlsSecretHash
	}
	if loki.credentialHash != "" {
		annotations[lokiSecretHashAnnotation] = loki.credentialHash
	}
	if loki.caHash != "" {
		annotations[lokiCAHashAnnotation] = loki.caHash
	}
	if len(annotations) == 0 {
		return nil
	}
	return annotations
}

// telemetryLokiPod carries pod-template inputs derived from Loki Secrets.
// disablePush is set when a referenced Loki Secret is missing or the
// credential Secret has no token, username, or password. A credential
// reason is kept when the CA Secret is also missing. An empty secretRef
// stays a valid unauthenticated endpoint.
type telemetryLokiPod struct {
	credentialHash string
	caHash         string
	disablePush    bool
	disableReason  string
}

// createTelemetryDeployment builds the desired Deployment for the telemetry service.
// Secret hashes are pod annotations so a data change rolls the pod.
func createTelemetryDeployment(jumpstarter *operatorv1alpha1.Jumpstarter, tlsSecretHash string, loki telemetryLokiPod) *appsv1.Deployment {
	if loki.disablePush && jumpstarter.Spec.Telemetry != nil {
		specCopy := *jumpstarter
		telCopy := *jumpstarter.Spec.Telemetry
		telCopy.Loki.URL = ""
		specCopy.Spec.Telemetry = &telCopy
		jumpstarter = &specCopy
	}
	t := jumpstarter.Spec.Telemetry
	labels := telemetryLabels(jumpstarter)

	replicas := telemetryReplicas(t)

	podAnnotations := telemetryPodAnnotations(tlsSecretHash, loki)

	// Base environment variables - CONTROLLER_KEY is always required for token validation
	envVars := []corev1.EnvVar{
		{
			Name: "CONTROLLER_KEY",
			ValueFrom: &corev1.EnvVarSource{
				SecretKeyRef: &corev1.SecretKeySelector{
					LocalObjectReference: corev1.LocalObjectReference{
						Name: "jumpstarter-controller-secret",
					},
					Key: "key",
				},
			},
		},
		// Advertised endpoint for self-signed SAN generation (must match controller ConfigMap).
		{Name: "GRPC_TELEMETRY_ENDPOINT", Value: telemetryEndpointFor(jumpstarter)},
	}

	var volumeMounts []corev1.VolumeMount
	var volumes []corev1.Volume

	// Add TLS certificate mount when TLS is configured (cert-manager or manual)
	tlsSecretName := telemetryTLSSecretName(jumpstarter)
	if tlsSecretName != "" {
		envVars = append(envVars,
			corev1.EnvVar{Name: "EXTERNAL_CERT_PEM", Value: "/tls/tls.crt"},
			corev1.EnvVar{Name: "EXTERNAL_KEY_PEM", Value: "/tls/tls.key"},
		)
		volumeMounts = append(volumeMounts, corev1.VolumeMount{
			Name:      "tls-certs",
			MountPath: "/tls",
			ReadOnly:  true,
		})
		// Set DefaultMode explicitly to avoid reconciliation loop
		defaultMode := int32(420)
		volumes = append(volumes, corev1.Volume{
			Name: "tls-certs",
			VolumeSource: corev1.VolumeSource{
				Secret: &corev1.SecretVolumeSource{
					SecretName:  tlsSecretName,
					DefaultMode: &defaultMode,
				},
			},
		})
	}

	if t.Loki.URL != "" && t.Loki.SecretRef != "" {
		optional := new(true)
		envVars = append(envVars,
			corev1.EnvVar{
				Name: "LOKI_USERNAME",
				ValueFrom: &corev1.EnvVarSource{
					SecretKeyRef: &corev1.SecretKeySelector{
						LocalObjectReference: corev1.LocalObjectReference{Name: t.Loki.SecretRef},
						Key:                  "username",
						Optional:             optional,
					},
				},
			},
			corev1.EnvVar{
				Name: "LOKI_PASSWORD",
				ValueFrom: &corev1.EnvVarSource{
					SecretKeyRef: &corev1.SecretKeySelector{
						LocalObjectReference: corev1.LocalObjectReference{Name: t.Loki.SecretRef},
						Key:                  "password",
						Optional:             optional,
					},
				},
			},
			corev1.EnvVar{
				Name: "LOKI_TOKEN",
				ValueFrom: &corev1.EnvVarSource{
					SecretKeyRef: &corev1.SecretKeySelector{
						LocalObjectReference: corev1.LocalObjectReference{Name: t.Loki.SecretRef},
						Key:                  "token",
						Optional:             optional,
					},
				},
			},
		)
	}

	if t.Loki.URL != "" && t.Loki.TLS.CASecretRef != "" {
		volumeMounts = append(volumeMounts, corev1.VolumeMount{
			Name:      lokiCAVolumeName,
			MountPath: lokiCAMountPath,
			ReadOnly:  true,
		})
		defaultMode := int32(420)
		volumes = append(volumes, corev1.Volume{
			Name: lokiCAVolumeName,
			VolumeSource: corev1.VolumeSource{
				Secret: &corev1.SecretVolumeSource{
					SecretName:  t.Loki.TLS.CASecretRef,
					DefaultMode: &defaultMode,
				},
			},
		})
	}

	return &appsv1.Deployment{
		ObjectMeta: metav1.ObjectMeta{
			Name:      fmt.Sprintf("%s-telemetry", jumpstarter.Name),
			Namespace: jumpstarter.Namespace,
			Labels:    labels,
		},
		Spec: appsv1.DeploymentSpec{
			Replicas:                &replicas,
			ProgressDeadlineSeconds: new(int32(600)),
			RevisionHistoryLimit:    new(int32(10)),
			Strategy: appsv1.DeploymentStrategy{
				Type: appsv1.RollingUpdateDeploymentStrategyType,
				RollingUpdate: &appsv1.RollingUpdateDeployment{
					MaxSurge:       &intstr.IntOrString{Type: intstr.String, StrVal: "25%"},
					MaxUnavailable: &intstr.IntOrString{Type: intstr.String, StrVal: "25%"},
				},
			},
			Selector: &metav1.LabelSelector{
				MatchLabels: labels,
			},
			Template: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{
					Labels:      labels,
					Annotations: podAnnotations,
				},
				Spec: corev1.PodSpec{
					RestartPolicy:                 corev1.RestartPolicyAlways,
					DNSPolicy:                     corev1.DNSClusterFirst,
					TerminationGracePeriodSeconds: new(int64(30)),
					Containers: []corev1.Container{
						{
							Name:            "telemetry",
							Image:           t.Image,
							ImagePullPolicy: t.ImagePullPolicy,
							Command:         []string{"/telemetry"},
							Args:            telemetryContainerArgs(t),
							Env:             envVars,
							VolumeMounts:    volumeMounts,
							Ports: []corev1.ContainerPort{
								{
									ContainerPort: int32(telemetryPort),
									Name:          grpcPortName,
									Protocol:      corev1.ProtocolTCP,
								},
								{
									ContainerPort: int32(telemetryMetricsPort),
									Name:          metricsPortName,
									Protocol:      corev1.ProtocolTCP,
								},
							},
							LivenessProbe: &corev1.Probe{
								ProbeHandler: corev1.ProbeHandler{
									HTTPGet: &corev1.HTTPGetAction{
										Path:   "/healthz",
										Port:   intstr.FromInt(telemetryMetricsPort),
										Scheme: corev1.URISchemeHTTP,
									},
								},
								InitialDelaySeconds: 10,
								PeriodSeconds:       20,
								TimeoutSeconds:      1,
								SuccessThreshold:    1,
								FailureThreshold:    3,
							},
							ReadinessProbe: &corev1.Probe{
								ProbeHandler: corev1.ProbeHandler{
									HTTPGet: &corev1.HTTPGetAction{
										Path:   "/readyz",
										Port:   intstr.FromInt(telemetryMetricsPort),
										Scheme: corev1.URISchemeHTTP,
									},
								},
								InitialDelaySeconds: 5,
								PeriodSeconds:       10,
								TimeoutSeconds:      1,
								SuccessThreshold:    1,
								FailureThreshold:    3,
							},
							Resources:                defaultTelemetryResources(t.Resources),
							TerminationMessagePath:   "/dev/termination-log",
							TerminationMessagePolicy: corev1.TerminationMessageReadFile,
							SecurityContext: &corev1.SecurityContext{
								AllowPrivilegeEscalation: new(false),
								Capabilities: &corev1.Capabilities{
									Drop: []corev1.Capability{"ALL"},
								},
							},
						},
					},
					SecurityContext: &corev1.PodSecurityContext{
						RunAsNonRoot: new(true),
						SeccompProfile: &corev1.SeccompProfile{
							Type: corev1.SeccompProfileTypeRuntimeDefault,
						},
					},
					Volumes:            volumes,
					ServiceAccountName: jumpstarter.Name + telemetrySASuffix,
				},
			},
		},
	}
}

// cleanupTelemetry removes telemetry resources when telemetry is disabled.
// GC cannot remove the cert-manager Certificate while the Jumpstarter CR still
// exists (GC only fires when the owner is deleted), so it is deleted explicitly.
func (r *JumpstarterReconciler) cleanupTelemetry(ctx context.Context, jumpstarter *operatorv1alpha1.Jumpstarter) error {
	log := logf.FromContext(ctx)

	deploymentName := fmt.Sprintf("%s-telemetry", jumpstarter.Name)
	dep := &appsv1.Deployment{}
	dep.Name = deploymentName
	dep.Namespace = jumpstarter.Namespace
	if err := r.Delete(ctx, dep); err != nil && !errors.IsNotFound(err) {
		return fmt.Errorf("failed to delete telemetry deployment: %w", err)
	} else if err == nil {
		log.Info("Deleted telemetry deployment", "name", deploymentName)
		r.emitEventf(jumpstarter, dep, corev1.EventTypeNormal, "TelemetryDeploymentDeleted", "DeleteDeployment",
			"Telemetry deployment deleted: name=%s", deploymentName)
	}

	certName := GetTelemetryCertSecretName(jumpstarter)
	cert := &certmanagerv1.Certificate{}
	cert.Name = certName
	cert.Namespace = jumpstarter.Namespace
	if err := r.Delete(ctx, cert); err != nil && !errors.IsNotFound(err) && !meta.IsNoMatchError(err) {
		return fmt.Errorf("failed to delete telemetry certificate: %w", err)
	} else if err == nil {
		log.Info("Deleted telemetry certificate", "name", certName)
	}

	saName := jumpstarter.Name + telemetrySASuffix
	sa := &corev1.ServiceAccount{}
	sa.Name = saName
	sa.Namespace = jumpstarter.Namespace
	if err := r.Delete(ctx, sa); err != nil && !errors.IsNotFound(err) {
		return fmt.Errorf("failed to delete telemetry service account: %w", err)
	} else if err == nil {
		log.Info("Deleted telemetry service account", "name", saName)
	}

	return nil
}

// GetTelemetryCertSecretName returns the name of the telemetry TLS secret.
func GetTelemetryCertSecretName(js *operatorv1alpha1.Jumpstarter) string {
	return js.Name + telemetryCertSuffix
}

// resolveTelemetryCA reads the CA certificate that exporters need to verify the
// telemetry TLS connection. For self-signed CA mode, the cert is in the CA secret.
// For external issuers, the user-provided caBundle is preferred; when absent, ca.crt
// from the issued telemetry TLS secret is used if present. An empty return with no
// error means exporters should rely on the system trust store (public CA issuers).
func (r *JumpstarterReconciler) resolveTelemetryCA(ctx context.Context, jumpstarter *operatorv1alpha1.Jumpstarter) (string, error) {
	if jumpstarter.Spec.CertManager.Server != nil && jumpstarter.Spec.CertManager.Server.IssuerRef != nil {
		if len(jumpstarter.Spec.CertManager.Server.IssuerRef.CABundle) > 0 {
			return string(jumpstarter.Spec.CertManager.Server.IssuerRef.CABundle), nil
		}
		return r.telemetryCAFromCertSecret(ctx, jumpstarter)
	}

	// Self-signed CA mode — read from the CA secret created by cert-manager
	caSecretName := jumpstarter.Name + caCertificateSuffix
	caSecret := &corev1.Secret{}
	if err := r.Get(ctx, client.ObjectKey{Name: caSecretName, Namespace: jumpstarter.Namespace}, caSecret); err != nil {
		return "", fmt.Errorf("CA secret %s not found: %w", caSecretName, err)
	}
	if cert, ok := caSecret.Data["tls.crt"]; ok {
		return string(cert), nil
	}
	return "", fmt.Errorf("CA secret %s missing tls.crt", caSecretName)
}

// telemetryCANeedsRequeue reports whether reconciliation should be requeued soon
// because the telemetry CA certificate is not yet available for the controller
// ConfigMap. External issuers without a CABundle intentionally have no inlined CA
// (exporters use the system trust store), so they never need a short requeue.
func (r *JumpstarterReconciler) telemetryCANeedsRequeue(ctx context.Context, jumpstarter *operatorv1alpha1.Jumpstarter) bool {
	if jumpstarter.Spec.Telemetry == nil || !jumpstarter.Spec.Telemetry.Enabled {
		return false
	}
	if !jumpstarter.Spec.CertManager.Enabled || isExternalIssuer(jumpstarter) {
		return false
	}
	caCert, err := r.resolveTelemetryCA(ctx, jumpstarter)
	return err != nil || caCert == ""
}

// telemetryCAFromCertSecret returns ca.crt from the issued telemetry TLS secret,
// when cert-manager includes it. Missing secret or key is not an error: external
// issuers backed by public CAs may not need an explicit bundle in the controller config.
func (r *JumpstarterReconciler) telemetryCAFromCertSecret(ctx context.Context, jumpstarter *operatorv1alpha1.Jumpstarter) (string, error) {
	secret := &corev1.Secret{}
	err := r.Get(ctx, client.ObjectKey{
		Name:      GetTelemetryCertSecretName(jumpstarter),
		Namespace: jumpstarter.Namespace,
	}, secret)
	if err != nil {
		if errors.IsNotFound(err) {
			return "", nil
		}
		return "", fmt.Errorf("telemetry TLS secret not found: %w", err)
	}
	if ca, ok := secret.Data["ca.crt"]; ok && len(ca) > 0 {
		return string(ca), nil
	}
	return "", nil
}

// telemetryEndpointFor returns the primary advertised endpoint, defaulting to TLS port 443.
// An empty result means the user must configure an externally reachable endpoint.
func telemetryEndpointFor(js *operatorv1alpha1.Jumpstarter) string {
	if js.Spec.Telemetry != nil && len(js.Spec.Telemetry.GRPC.Endpoints) > 0 {
		return ensurePort(js.Spec.Telemetry.GRPC.Endpoints[0].Address, "443")
	}
	return ""
}

// telemetryLabels returns the standard labels for telemetry resources.
func telemetryLabels(jumpstarter *operatorv1alpha1.Jumpstarter) map[string]string {
	return map[string]string{
		"component":  "telemetry",
		"app":        telemetryComponentApp,
		"controller": jumpstarter.Name,
	}
}

// defaultTelemetryResources returns sensible defaults for the telemetry pod if no
// explicit resource requirements are provided.
func defaultTelemetryResources(spec corev1.ResourceRequirements) corev1.ResourceRequirements {
	if len(spec.Requests) == 0 && len(spec.Limits) == 0 && len(spec.Claims) == 0 {
		return corev1.ResourceRequirements{
			Requests: corev1.ResourceList{
				corev1.ResourceCPU:    resource.MustParse("50m"),
				corev1.ResourceMemory: resource.MustParse("128Mi"),
			},
			Limits: corev1.ResourceList{
				corev1.ResourceCPU:    resource.MustParse("500m"),
				corev1.ResourceMemory: resource.MustParse("256Mi"),
			},
		}
	}
	return spec
}
