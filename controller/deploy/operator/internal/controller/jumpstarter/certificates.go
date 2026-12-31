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
	"fmt"
	"maps"
	"net"
	"slices"
	"time"

	certmanagerv1 "github.com/cert-manager/cert-manager/pkg/apis/certmanager/v1"
	cmmeta "github.com/cert-manager/cert-manager/pkg/apis/meta/v1"
	operatorv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/deploy/operator/api/v1alpha1"
	"github.com/jumpstarter-dev/jumpstarter/controller/deploy/operator/internal/controller/jumpstarter/endpoints"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	logf "sigs.k8s.io/controller-runtime/pkg/log"
)

const (
	// Default certificate durations
	defaultCADuration   = 87600 * time.Hour // 10 years
	defaultCertDuration = 8760 * time.Hour  // 1 year
	defaultRenewBefore  = 360 * time.Hour   // 15 days

	// Issuer and Certificate naming
	selfSignedIssuerSuffix = "-selfsigned-issuer"
	caIssuerSuffix         = "-ca-p384-issuer"
	caCertificateSuffix    = "-ca-p384"
	controllerCertSuffix   = "-controller-tls"
	routerCertSuffix       = "-router-%d-tls"

	// The P-256 CA that operators before the P-384 one created
	legacyCAIssuerSuffix      = "-ca-issuer"
	legacyCACertificateSuffix = "-ca"

	// CA ConfigMap naming
	caConfigMapSuffix = "-service-ca-cert"
)

// getServerCertDurationSettings
// extracts certificate duration settings from the Jumpstarter spec.
// Returns caDuration, certDuration, and renewBefore with defaults applied if not configured.
func getServerCertDurationSettings(js *operatorv1alpha1.Jumpstarter) (time.Duration, time.Duration, time.Duration) {
	caDuration := defaultCADuration
	certDuration := defaultCertDuration
	renewBefore := defaultRenewBefore

	if js.Spec.CertManager.Server != nil && js.Spec.CertManager.Server.SelfSigned != nil {
		cfg := js.Spec.CertManager.Server.SelfSigned
		if cfg.CADuration != nil {
			caDuration = cfg.CADuration.Duration
		}
		if cfg.CertDuration != nil {
			certDuration = cfg.CertDuration.Duration
		}
		if cfg.RenewBefore != nil {
			renewBefore = cfg.RenewBefore.Duration
		}
	}

	return caDuration, certDuration, renewBefore
}

// reconcileCertificates reconciles all cert-manager resources for TLS certificates.
// This is the main entry point called from Reconcile() when cert-manager is enabled.
func (r *JumpstarterReconciler) reconcileCertificates(ctx context.Context, js *operatorv1alpha1.Jumpstarter) error {
	log := logf.FromContext(ctx)

	if !js.Spec.CertManager.Enabled {
		// If cert-manager integration is disabled, still create empty CA ConfigMap for consistency
		if err := r.reconcileCAConfigMap(ctx, js); err != nil {
			return fmt.Errorf("failed to reconcile CA ConfigMap: %w", err)
		}
		log.V(1).Info("cert-manager integration disabled, skipping certificate reconciliation")
		return nil
	}

	log.Info("Reconciling cert-manager resources")

	// Determine issuer reference based on configuration
	issuerRef, err := r.reconcileIssuer(ctx, js)
	if err != nil {
		return fmt.Errorf("failed to reconcile issuer: %w", err)
	}

	// Skip certificate creation if no issuer is configured
	if issuerRef.Name == "" {
		log.Info("No issuer configured, skipping certificate creation")
		return nil
	}

	// Create controller certificate
	if err := r.reconcileControllerCertificate(ctx, js, issuerRef); err != nil {
		return fmt.Errorf("failed to reconcile controller certificate: %w", err)
	}

	// Create router certificates (one per replica)
	for i := int32(0); i < routerReplicas(&js.Spec.Routers); i++ {
		if err := r.reconcileRouterCertificate(ctx, js, issuerRef, i); err != nil {
			return fmt.Errorf("failed to reconcile router %d certificate: %w", i, err)
		}
	}

	// Create telemetry certificate if telemetry is enabled
	if js.Spec.Telemetry != nil && js.Spec.Telemetry.Enabled {
		if err := r.reconcileTelemetryCertificate(ctx, js, issuerRef); err != nil {
			return fmt.Errorf("failed to reconcile telemetry certificate: %w", err)
		}
	}

	// Reconcile CA ConfigMap AFTER certificates are created
	// This ensures cert-manager has had a chance to create the CA secret
	// which we need to populate the ConfigMap for the login service
	if err := r.reconcileCAConfigMap(ctx, js); err != nil {
		return fmt.Errorf("failed to reconcile CA ConfigMap: %w", err)
	}

	return nil
}

// reconcileIssuer reconciles the cert-manager Issuer based on configuration.
// Returns the issuer reference to use for certificate issuance.
func (r *JumpstarterReconciler) reconcileIssuer(ctx context.Context, js *operatorv1alpha1.Jumpstarter) (cmmeta.ObjectReference, error) {
	log := logf.FromContext(ctx)

	// If external issuer is specified, use it directly
	if js.Spec.CertManager.Server != nil && js.Spec.CertManager.Server.IssuerRef != nil {
		ref := js.Spec.CertManager.Server.IssuerRef
		log.Info("Using external issuer", "name", ref.Name, "kind", ref.Kind)
		return cmmeta.ObjectReference{
			Name:  ref.Name,
			Kind:  ref.Kind,
			Group: ref.Group,
		}, nil
	}

	// Check if self-signed mode is enabled
	// Default to true if SelfSigned config is nil or Enabled is not explicitly set
	selfSignedEnabled := true
	if js.Spec.CertManager.Server != nil && js.Spec.CertManager.Server.SelfSigned != nil {
		selfSignedEnabled = js.Spec.CertManager.Server.SelfSigned.Enabled
	}

	if selfSignedEnabled {
		log.Info("Using self-signed CA mode")
		return r.reconcileSelfSignedIssuer(ctx, js)
	}

	// Self-signed is disabled and no external issuer is configured
	// Return empty issuer reference - status update will handle the error condition
	log.Info("Self-signed CA is disabled and no external issuer configured, skipping issuer creation")
	return cmmeta.ObjectReference{}, nil
}

// reconcileSelfSignedIssuer creates the operator-managed CA:
// 1. The issuer that signs the CA certificate
// 2. The CA certificate
// 3. A CA Issuer that uses the CA certificate's secret
func (r *JumpstarterReconciler) reconcileSelfSignedIssuer(ctx context.Context, js *operatorv1alpha1.Jumpstarter) (cmmeta.ObjectReference, error) {
	log := logf.FromContext(ctx)

	// Get duration settings
	caDuration, _, renewBefore := getServerCertDurationSettings(js)

	caParentRef, err := r.reconcileCAParentIssuer(ctx, js)
	if err != nil {
		return cmmeta.ObjectReference{}, err
	}

	caCertName := js.Name + caCertificateSuffix

	// Ensure renewBefore is less than duration
	caRenewBefore := renewBefore
	if renewBefore >= caDuration {
		caRenewBefore = caDuration / 2
		log.V(1).Info("Capping CA certificate renewBefore duration",
			"configured", renewBefore,
			"caDuration", caDuration,
			"adjusted", caRenewBefore)
	}

	caCert := &certmanagerv1.Certificate{
		ObjectMeta: metav1.ObjectMeta{
			Name:      caCertName,
			Namespace: js.Namespace,
			Labels: map[string]string{
				"app":                          js.Name,
				"app.kubernetes.io/managed-by": "jumpstarter-operator",
			},
		},
		Spec: certmanagerv1.CertificateSpec{
			IsCA:        true,
			CommonName:  caCertName,
			SecretName:  caCertName,
			Duration:    &metav1.Duration{Duration: caDuration},
			RenewBefore: &metav1.Duration{Duration: caRenewBefore},
			PrivateKey: &certmanagerv1.CertificatePrivateKey{
				Algorithm: certmanagerv1.ECDSAKeyAlgorithm,
				Size:      384,
				// Configs trust this key, so a reissued CA certificate must keep it.
				RotationPolicy: certmanagerv1.RotationPolicyNever,
			},
			IssuerRef: caParentRef,
		},
	}

	if err := r.reconcileCertificateResource(ctx, js, caCert); err != nil {
		return cmmeta.ObjectReference{}, fmt.Errorf("failed to reconcile CA certificate: %w", err)
	}
	log.Info("Reconciled CA certificate", "name", caCertName, "issuer", caParentRef.Name)

	return r.reconcileManagedIssuer(ctx, js, js.Name+caIssuerSuffix, certmanagerv1.IssuerConfig{
		CA: &certmanagerv1.CAIssuer{SecretName: caCertName},
	})
}

// reconcileCAParentIssuer returns the issuer that signs the CA certificate.
// Where the P-256 CA of an older operator exists, it signs the new CA, so configs
// that only trust the old one still verify the servers. Otherwise the CA is self-signed.
func (r *JumpstarterReconciler) reconcileCAParentIssuer(ctx context.Context, js *operatorv1alpha1.Jumpstarter) (cmmeta.ObjectReference, error) {
	legacyCAName := js.Name + legacyCACertificateSuffix
	err := r.Get(ctx, types.NamespacedName{Name: legacyCAName, Namespace: js.Namespace}, &corev1.Secret{})
	if apierrors.IsNotFound(err) {
		return r.reconcileManagedIssuer(ctx, js, js.Name+selfSignedIssuerSuffix, certmanagerv1.IssuerConfig{
			SelfSigned: &certmanagerv1.SelfSignedIssuer{},
		})
	}
	if err != nil {
		return cmmeta.ObjectReference{}, fmt.Errorf("failed to get legacy CA secret %s: %w", legacyCAName, err)
	}

	return r.reconcileManagedIssuer(ctx, js, js.Name+legacyCAIssuerSuffix, certmanagerv1.IssuerConfig{
		CA: &certmanagerv1.CAIssuer{SecretName: legacyCAName},
	})
}

// reconcileManagedIssuer creates or updates a namespaced Issuer and returns a reference to it.
func (r *JumpstarterReconciler) reconcileManagedIssuer(ctx context.Context, js *operatorv1alpha1.Jumpstarter, name string, config certmanagerv1.IssuerConfig) (cmmeta.ObjectReference, error) {
	issuer := &certmanagerv1.Issuer{
		ObjectMeta: metav1.ObjectMeta{
			Name:      name,
			Namespace: js.Namespace,
			Labels: map[string]string{
				"app":                          js.Name,
				"app.kubernetes.io/managed-by": "jumpstarter-operator",
			},
		},
		Spec: certmanagerv1.IssuerSpec{IssuerConfig: config},
	}
	if err := r.reconcileIssuerResource(ctx, js, issuer); err != nil {
		return cmmeta.ObjectReference{}, err
	}
	logf.FromContext(ctx).Info("Reconciled issuer", "name", name)

	return cmmeta.ObjectReference{Name: name, Kind: "Issuer", Group: "cert-manager.io"}, nil
}

// reconcileServerCertificate is a helper that creates a TLS certificate for a server component.
func (r *JumpstarterReconciler) reconcileServerCertificate(
	ctx context.Context,
	js *operatorv1alpha1.Jumpstarter,
	issuerRef cmmeta.ObjectReference,
	certName string,
	component string,
	dnsNames []string,
	extraLabels map[string]string,
) error {
	log := logf.FromContext(ctx)

	// Get duration settings
	_, certDuration, renewBefore := getServerCertDurationSettings(js)

	// Ensure renewBefore is less than duration
	adjustedRenewBefore := renewBefore
	if renewBefore >= certDuration {
		adjustedRenewBefore = certDuration / 2
		logFields := []any{
			"component", component,
			"configured", renewBefore,
			"certDuration", certDuration,
			"adjusted", adjustedRenewBefore,
		}
		log.V(1).Info("Capping certificate renewBefore duration", logFields...)
	}

	// Build labels
	labels := map[string]string{
		"app":                          js.Name,
		"app.kubernetes.io/managed-by": "jumpstarter-operator",
		"component":                    component,
	}
	maps.Copy(labels, extraLabels)

	// Separate IP addresses from DNS names for cert-manager v1 compatibility
	var dns []string
	var ipAddrs []string
	for _, name := range dnsNames {
		if ip := net.ParseIP(name); ip != nil {
			ipAddrs = append(ipAddrs, name)
		} else {
			dns = append(dns, name)
		}
	}

	cert := &certmanagerv1.Certificate{
		ObjectMeta: metav1.ObjectMeta{
			Name:      certName,
			Namespace: js.Namespace,
			Labels:    labels,
		},
		Spec: certmanagerv1.CertificateSpec{
			SecretName:  certName,
			Duration:    &metav1.Duration{Duration: certDuration},
			RenewBefore: &metav1.Duration{Duration: adjustedRenewBefore},
			PrivateKey: &certmanagerv1.CertificatePrivateKey{
				Algorithm: certmanagerv1.ECDSAKeyAlgorithm,
				Size:      384,
				// Without this, cert-manager before 1.18 refuses to replace a P-256 key.
				RotationPolicy: certmanagerv1.RotationPolicyAlways,
			},
			DNSNames:    dns,
			IPAddresses: ipAddrs,
			IssuerRef:   issuerRef,
			Usages: []certmanagerv1.KeyUsage{
				certmanagerv1.UsageServerAuth,
				certmanagerv1.UsageDigitalSignature,
				certmanagerv1.UsageKeyEncipherment,
			},
		},
	}

	if err := r.reconcileCertificateResource(ctx, js, cert); err != nil {
		return err
	}

	log.Info("Reconciled certificate", "name", certName, "component", component, "dnsNames", dnsNames)
	return nil
}

// reconcileControllerCertificate creates the TLS certificate for the controller.
func (r *JumpstarterReconciler) reconcileControllerCertificate(ctx context.Context, js *operatorv1alpha1.Jumpstarter, issuerRef cmmeta.ObjectReference) error {
	certName := js.Name + controllerCertSuffix
	includeInternalNames := !isExternalIssuer(js)
	dnsNames := r.collectControllerDNSNames(js, includeInternalNames)
	return r.reconcileServerCertificate(ctx, js, issuerRef, certName, "controller", dnsNames, nil)
}

// reconcileRouterCertificate creates the TLS certificate for a specific router replica.
func (r *JumpstarterReconciler) reconcileRouterCertificate(ctx context.Context, js *operatorv1alpha1.Jumpstarter, issuerRef cmmeta.ObjectReference, replicaIndex int32) error {
	certName := fmt.Sprintf(js.Name+routerCertSuffix, replicaIndex)
	includeInternalNames := !isExternalIssuer(js)
	dnsNames := r.collectRouterDNSNames(js, replicaIndex, includeInternalNames)
	extraLabels := map[string]string{
		"router-index": fmt.Sprintf("%d", replicaIndex),
	}
	return r.reconcileServerCertificate(ctx, js, issuerRef, certName, "router", dnsNames, extraLabels)
}

// reconcileTelemetryCertificate creates the TLS certificate for the telemetry service.
func (r *JumpstarterReconciler) reconcileTelemetryCertificate(ctx context.Context, js *operatorv1alpha1.Jumpstarter, issuerRef cmmeta.ObjectReference) error {
	certName := GetTelemetryCertSecretName(js)
	includeInternalNames := !isExternalIssuer(js)
	dnsNames := r.collectTelemetryDNSNames(js, includeInternalNames)
	if len(dnsNames) == 0 {
		return fmt.Errorf("telemetry requires a public grpc.endpoints address or baseDomain when using an external issuer")
	}
	return r.reconcileServerCertificate(ctx, js, issuerRef, certName, "telemetry", dnsNames, nil)
}

// collectTelemetryDNSNames collects all DNS names for the telemetry certificate.
func (r *JumpstarterReconciler) collectTelemetryDNSNames(js *operatorv1alpha1.Jumpstarter, includeInternalNames bool) []string {
	var dnsNames []string
	if includeInternalNames {
		dnsNames = append(dnsNames,
			telemetryServiceName,
			fmt.Sprintf("%s.%s", telemetryServiceName, js.Namespace),
			fmt.Sprintf("%s.%s.svc", telemetryServiceName, js.Namespace),
			fmt.Sprintf("%s.%s.svc.cluster.local", telemetryServiceName, js.Namespace),
		)
	}
	if js.Spec.Telemetry != nil {
		for _, endpoint := range js.Spec.Telemetry.GRPC.Endpoints {
			if host := endpoints.ExtractHostname(endpoint.Address); host != "" && !contains(dnsNames, host) {
				dnsNames = append(dnsNames, host)
			}
		}
	}
	return dnsNames
}

// collectControllerDNSNames collects all DNS names for the controller certificate.
// When includeInternalNames is false, internal Kubernetes service DNS names are
// omitted so that external issuers (e.g. ACME/Let's Encrypt) don't attempt to
// validate cluster-local domains they cannot resolve.
func (r *JumpstarterReconciler) collectControllerDNSNames(js *operatorv1alpha1.Jumpstarter, includeInternalNames bool) []string {
	dnsNames := make([]string, 0)

	if includeInternalNames {
		dnsNames = append(dnsNames,
			fmt.Sprintf("%s-controller", js.Name),
			fmt.Sprintf("%s-controller.%s", js.Name, js.Namespace),
			fmt.Sprintf("%s-controller.%s.svc", js.Name, js.Namespace),
			fmt.Sprintf("%s-controller.%s.svc.cluster.local", js.Name, js.Namespace),
		)
	}

	// Add DNS names from configured endpoints
	for _, endpoint := range js.Spec.Controller.GRPC.Endpoints {
		if endpoint.Address != "" {
			host := endpoints.ExtractHostname(endpoint.Address)
			if host != "" && !contains(dnsNames, host) {
				dnsNames = append(dnsNames, host)
			}
		}
	}

	// Add default domain-based name
	if js.Spec.BaseDomain != "" {
		defaultName := fmt.Sprintf("grpc.%s", js.Spec.BaseDomain)
		if !contains(dnsNames, defaultName) {
			dnsNames = append(dnsNames, defaultName)
		}
	}

	return dnsNames
}

// collectRouterDNSNames collects all DNS names for a specific router replica certificate.
// When includeInternalNames is false, internal Kubernetes service DNS names are
// omitted so that external issuers (e.g. ACME/Let's Encrypt) don't attempt to
// validate cluster-local domains they cannot resolve.
func (r *JumpstarterReconciler) collectRouterDNSNames(js *operatorv1alpha1.Jumpstarter, replicaIndex int32, includeInternalNames bool) []string {
	dnsNames := make([]string, 0)

	if includeInternalNames {
		serviceName := fmt.Sprintf("%s-router-%d", js.Name, replicaIndex)
		dnsNames = append(dnsNames,
			serviceName,
			fmt.Sprintf("%s.%s", serviceName, js.Namespace),
			fmt.Sprintf("%s.%s.svc", serviceName, js.Namespace),
			fmt.Sprintf("%s.%s.svc.cluster.local", serviceName, js.Namespace),
		)
	}

	// Add DNS names from configured endpoints (with replica substitution)
	for _, endpoint := range js.Spec.Routers.GRPC.Endpoints {
		if endpoint.Address != "" {
			address := r.substituteReplica(endpoint.Address, replicaIndex)
			host := endpoints.ExtractHostname(address)
			if host != "" && !contains(dnsNames, host) {
				dnsNames = append(dnsNames, host)
			}
		}
	}

	// Add default domain-based name
	if js.Spec.BaseDomain != "" {
		defaultName := fmt.Sprintf("router-%d.%s", replicaIndex, js.Spec.BaseDomain)
		if !contains(dnsNames, defaultName) {
			dnsNames = append(dnsNames, defaultName)
		}
	}

	return dnsNames
}

// reconcileIssuerResource creates or updates an Issuer resource.
func (r *JumpstarterReconciler) reconcileIssuerResource(ctx context.Context, js *operatorv1alpha1.Jumpstarter, issuer *certmanagerv1.Issuer) error {
	existing := &certmanagerv1.Issuer{}
	existing.Name = issuer.Name
	existing.Namespace = issuer.Namespace

	op, err := controllerutil.CreateOrUpdate(ctx, r.Client, existing, func() error {
		existing.Labels = issuer.Labels
		existing.Spec = issuer.Spec
		return controllerutil.SetControllerReference(js, existing, r.Scheme)
	})

	if err != nil {
		return fmt.Errorf("failed to reconcile issuer %s: %w", issuer.Name, err)
	}

	logf.FromContext(ctx).V(1).Info("Issuer reconciled", "name", issuer.Name, "operation", op)
	return nil
}

// reconcileCertificateResource creates or updates a Certificate resource.
func (r *JumpstarterReconciler) reconcileCertificateResource(ctx context.Context, js *operatorv1alpha1.Jumpstarter, cert *certmanagerv1.Certificate) error {
	existing := &certmanagerv1.Certificate{}
	existing.Name = cert.Name
	existing.Namespace = cert.Namespace

	op, err := controllerutil.CreateOrUpdate(ctx, r.Client, existing, func() error {
		existing.Labels = cert.Labels
		existing.Spec = cert.Spec
		return controllerutil.SetControllerReference(js, existing, r.Scheme)
	})

	if err != nil {
		return fmt.Errorf("failed to reconcile certificate %s: %w", cert.Name, err)
	}

	logf.FromContext(ctx).V(1).Info("Certificate reconciled", "name", cert.Name, "operation", op)
	return nil
}

// reconcileCAConfigMap creates or updates the CA certificate ConfigMap.
// This ConfigMap contains the CA bundle that clients can use to verify TLS connections.
// The ConfigMap is ALWAYS created to ensure proper cleanup during configuration transitions.
// This configmap is used by jmp admin cli when creating exporters or clients.
func (r *JumpstarterReconciler) reconcileCAConfigMap(ctx context.Context, js *operatorv1alpha1.Jumpstarter) error {
	log := logf.FromContext(ctx)

	// fixed name because we only support one "jumpstater" per namespace, and
	// we want to ensure that the CA configmap is findable by jmp admin cli
	// when creating exporters or clients
	configMapName := "jumpstarter" + caConfigMapSuffix
	caCert := ""

	// If cert-manager is disabled, create empty ConfigMap
	if !js.Spec.CertManager.Enabled {
		log.V(1).Info("cert-manager disabled, creating empty CA ConfigMap")
	} else if js.Spec.CertManager.Server != nil && js.Spec.CertManager.Server.IssuerRef != nil {
		// External issuer mode
		if len(js.Spec.CertManager.Server.IssuerRef.CABundle) > 0 {
			// Use provided CA bundle
			caCert = string(js.Spec.CertManager.Server.IssuerRef.CABundle)
			log.V(1).Info("Using CA bundle from external issuer configuration")
		} else {
			// External issuer without CA bundle - leave empty (publicly trusted CA)
			log.V(1).Info("External issuer without CA bundle, creating empty CA ConfigMap")
		}
	} else {
		// Self-signed CA mode - read from CA secret
		selfSignedEnabled := true
		if js.Spec.CertManager.Server != nil && js.Spec.CertManager.Server.SelfSigned != nil {
			selfSignedEnabled = js.Spec.CertManager.Server.SelfSigned.Enabled
		}

		if selfSignedEnabled {
			caSecretName := js.Name + caCertificateSuffix
			caSecret := &corev1.Secret{}
			err := r.Get(ctx, types.NamespacedName{
				Name:      caSecretName,
				Namespace: js.Namespace,
			}, caSecret)
			if err != nil {
				if !apierrors.IsNotFound(err) {
					// Transient/API/RBAC error - return to requeue and retry
					return fmt.Errorf("failed to get CA secret %s: %w", caSecretName, err)
				}
				// CA secret doesn't exist yet - this is expected during initial setup
				// Return error to trigger requeue, so we wait for cert-manager to create the CA
				log.Info("CA secret not found, waiting for cert-manager to create it", "secret", caSecretName)
				return fmt.Errorf("CA secret %s not found, waiting for cert-manager: %w", caSecretName, err)
			} else if cert, ok := caSecret.Data["tls.crt"]; ok {
				caCert = string(cert)
				log.V(1).Info("Using CA certificate from self-signed CA secret", "secret", caSecretName)
			} else {
				log.V(1).Info("CA secret missing tls.crt key, waiting for cert-manager", "secret", caSecretName)
				return fmt.Errorf("CA secret %s missing tls.crt key", caSecretName)
			}
		} else {
			// Self-signed disabled and no external issuer - leave empty
			log.V(1).Info("Self-signed CA disabled, creating empty CA ConfigMap")
		}
	}

	// Create the ConfigMap
	labels := map[string]string{
		"app":                          js.Name,
		"app.kubernetes.io/managed-by": "jumpstarter-operator",
	}

	desiredConfigMap := &corev1.ConfigMap{
		ObjectMeta: metav1.ObjectMeta{
			Name:      configMapName,
			Namespace: js.Namespace,
			Labels:    labels,
		},
		Data: map[string]string{
			"ca.crt": caCert,
		},
	}

	existingConfigMap := &corev1.ConfigMap{}
	existingConfigMap.Name = desiredConfigMap.Name
	existingConfigMap.Namespace = desiredConfigMap.Namespace

	op, err := controllerutil.CreateOrUpdate(ctx, r.Client, existingConfigMap, func() error {
		existingConfigMap.Labels = desiredConfigMap.Labels
		existingConfigMap.Data = desiredConfigMap.Data
		return controllerutil.SetControllerReference(js, existingConfigMap, r.Scheme)
	})

	if err != nil {
		return fmt.Errorf("failed to reconcile CA ConfigMap %s: %w", configMapName, err)
	}

	log.Info("CA ConfigMap reconciled", "name", configMapName, "operation", op, "hasCA", caCert != "")
	return nil
}

// GetCAConfigMapName returns the name of the CA certificate ConfigMap.
// The name is fixed to "jumpstarter-service-ca-cert" for discoverability by jmp admin cli.
func GetCAConfigMapName(js *operatorv1alpha1.Jumpstarter) string {
	return "jumpstarter" + caConfigMapSuffix
}

// GetControllerCertSecretName returns the name of the controller TLS secret.
func GetControllerCertSecretName(js *operatorv1alpha1.Jumpstarter) string {
	return js.Name + controllerCertSuffix
}

// GetRouterCertSecretName returns the name of a router TLS secret.
func GetRouterCertSecretName(js *operatorv1alpha1.Jumpstarter, replicaIndex int32) string {
	return fmt.Sprintf(js.Name+routerCertSuffix, replicaIndex)
}

// isExternalIssuer returns true when the Jumpstarter CR is configured to use
// an external cert-manager Issuer/ClusterIssuer rather than the operator-managed
// self-signed CA.
func isExternalIssuer(js *operatorv1alpha1.Jumpstarter) bool {
	return js.Spec.CertManager.Server != nil && js.Spec.CertManager.Server.IssuerRef != nil
}

// contains checks if a string slice contains a specific string.
func contains(slice []string, str string) bool {
	return slices.Contains(slice, str)
}
