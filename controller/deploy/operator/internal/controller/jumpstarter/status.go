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

package jumpstarter

import (
	"context"
	"fmt"

	certmanagerv1 "github.com/cert-manager/cert-manager/pkg/apis/certmanager/v1"
	operatorv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/deploy/operator/api/v1alpha1"
	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apiextensionsv1 "k8s.io/apiextensions-apiserver/pkg/apis/apiextensions/v1"
	"k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	logf "sigs.k8s.io/controller-runtime/pkg/log"
)

// Reasons of the Reconciled condition.
const (
	reasonReconcileSucceeded = "Succeeded"
	reasonReconcileFailed    = "Failed"
)

// updateStatus updates the status conditions of the Jumpstarter resource from
// the cluster as it is now. Ready reports whether the components serve;
// Reconciled reports reconcileErr, the error the reconcile returns (nil when
// it succeeded). serviceMonitor is nil when the reconcile stopped before the
// observability stage, which leaves that condition unchanged.
func (r *JumpstarterReconciler) updateStatus(
	ctx context.Context,
	js *operatorv1alpha1.Jumpstarter,
	serviceMonitor *serviceMonitorResult,
	reconcileErr error,
) error {
	log := logf.FromContext(ctx)

	prevReady := meta.IsStatusConditionTrue(js.Status.Conditions, operatorv1alpha1.ConditionTypeReady)

	// Track overall readiness
	allReady := true
	var messages []string

	// Check cert-manager related conditions if enabled
	if js.Spec.CertManager.Enabled {
		// Check if cert-manager CRDs are available
		certManagerAvailable := r.checkCertManagerCRDs(ctx)
		setCondition(js, operatorv1alpha1.ConditionTypeCertManagerAvailable,
			certManagerAvailable,
			conditionReason(certManagerAvailable, "CRDsInstalled", "CRDsNotFound"),
			conditionMessage(certManagerAvailable, "cert-manager CRDs are available", "cert-manager CRDs not found in cluster"))
		if !certManagerAvailable {
			allReady = false
			messages = append(messages, "cert-manager CRDs not available")
		}

		// Check issuer readiness
		issuerReady, issuerMsg := r.checkIssuerReady(ctx, js)
		setCondition(js, operatorv1alpha1.ConditionTypeIssuerReady,
			issuerReady,
			conditionReason(issuerReady, "IssuerReady", "IssuerNotReady"),
			issuerMsg)
		if !issuerReady {
			allReady = false
			messages = append(messages, issuerMsg)
		}

		// Check controller certificate readiness.
		// Skip the blocking check when the controller is suspended (replicas==0) —
		// no pod will serve TLS so a missing/pending certificate should not block Ready.
		controllerCertReady, certMsg := r.checkControllerCertificateReady(ctx, js)
		if controllerReplicas(&js.Spec.Controller) == 0 {
			controllerCertReady = true
			certMsg = "Controller suspended (replicas: 0), certificate check skipped"
		}
		setCondition(js, operatorv1alpha1.ConditionTypeControllerCertificateReady,
			controllerCertReady,
			conditionReason(controllerCertReady, "CertificateReady", "CertificatePending"),
			certMsg)
		if !controllerCertReady {
			allReady = false
			messages = append(messages, certMsg)
		}

		// Check router certificates readiness.
		// Skip the blocking check when routers are suspended (replicas==0).
		routerCertsReady, routerMsg := r.checkRouterCertificatesReady(ctx, js)
		if routerReplicas(&js.Spec.Routers) == 0 {
			routerCertsReady = true
			routerMsg = "Routers suspended (replicas: 0), certificate check skipped"
		}
		setCondition(js, operatorv1alpha1.ConditionTypeRouterCertificatesReady,
			routerCertsReady,
			conditionReason(routerCertsReady, "AllCertificatesReady", "CertificatesPending"),
			routerMsg)
		if !routerCertsReady {
			allReady = false
			messages = append(messages, routerMsg)
		}
	}

	// Check controller deployment readiness
	controllerReady, controllerMsg := r.checkControllerDeploymentReady(ctx, js)
	controllerReason := conditionReason(controllerReady, "DeploymentAvailable", "DeploymentNotAvailable")
	if controllerReplicas(&js.Spec.Controller) == 0 {
		controllerReason = "Suspended"
	}
	setCondition(js, operatorv1alpha1.ConditionTypeControllerDeploymentReady,
		controllerReady, controllerReason, controllerMsg)
	if !controllerReady {
		allReady = false
		messages = append(messages, controllerMsg)
	}

	// Check router deployments readiness
	routersReady, routersMsg := r.checkRouterDeploymentsReady(ctx, js)
	routersReason := conditionReason(routersReady, "AllDeploymentsAvailable", "DeploymentsNotAvailable")
	if routerReplicas(&js.Spec.Routers) == 0 {
		routersReason = "Suspended"
	}
	setCondition(js, operatorv1alpha1.ConditionTypeRouterDeploymentsReady,
		routersReady, routersReason, routersMsg)
	if !routersReady {
		allReady = false
		messages = append(messages, routersMsg)
	}

	// Check telemetry deployment readiness (only if enabled), clear stale condition when disabled.
	if js.Spec.Telemetry != nil && js.Spec.Telemetry.Enabled {
		telReady, telMsg := r.checkTelemetryDeploymentReady(ctx, js)
		telReason := conditionReason(telReady, "DeploymentAvailable", "DeploymentNotAvailable")
		if js.Spec.Telemetry != nil && telemetryReplicas(js.Spec.Telemetry) == 0 {
			telReason = "Suspended"
		}
		setCondition(js, operatorv1alpha1.ConditionTypeTelemetryDeploymentReady,
			telReady, telReason, telMsg)
		if !telReady {
			allReady = false
			messages = append(messages, telMsg)
		}
	} else {
		meta.RemoveStatusCondition(&js.Status.Conditions, operatorv1alpha1.ConditionTypeTelemetryDeploymentReady)
	}

	// Check ExporterSet controller deployments readiness (only if configured).
	// When ExporterSets is configured but no active provisioners remain (all disabled or
	// suspended via replicas: 0), set the condition to True/Suspended so a previous stale
	// False condition does not block overall readiness.
	if js.Spec.ExporterSets != nil {
		if hasEnabledProvisioners(js.Spec.ExporterSets.Provisioners) {
			esReady, esMsg := r.checkExporterSetControllersReady(ctx, js)
			setCondition(js, operatorv1alpha1.ConditionTypeExporterSetControllersReady,
				esReady,
				conditionReason(esReady, "AllControllersAvailable", "ControllersNotAvailable"),
				esMsg)
			if !esReady {
				allReady = false
				messages = append(messages, esMsg)
			}
		} else {
			idleReason, idleMsg := exporterSetControllersIdleState(js.Spec.ExporterSets.Provisioners)
			setCondition(js, operatorv1alpha1.ConditionTypeExporterSetControllersReady,
				true,
				idleReason,
				idleMsg)
		}
	}

	// The Prometheus Operator integration is informational and deliberately
	// excluded from allReady: its absence must not report Jumpstarter as degraded.
	emitServiceMonitorCRDMissing := serviceMonitor != nil && reconcileObservabilityStatus(js, *serviceMonitor)

	readyMessage := "All components are ready"
	if !allReady {
		readyMessage = fmt.Sprintf("Components not ready: %v", messages)
	}
	setCondition(js, operatorv1alpha1.ConditionTypeReady,
		allReady,
		conditionReason(allReady, "AllComponentsReady", "ComponentsNotReady"),
		readyMessage)

	emitReconcileFailed := setReconciledCondition(js, reconcileErr)

	emitReady := !prevReady && allReady
	emitDegraded := prevReady && !allReady

	// Update the status
	if err := r.Status().Update(ctx, js); err != nil {
		log.Error(err, "Failed to update Jumpstarter status")
		return err
	}

	// Emit only after status update succeeds.
	if emitReady {
		r.emitEventf(js, nil, corev1.EventTypeNormal, "DeploymentReady", "UpdateStatus",
			"All Jumpstarter components are ready: name=%s namespace=%s", js.Name, js.Namespace)
	} else if emitDegraded {
		r.emitEventf(js, nil, corev1.EventTypeWarning, "DeploymentDegraded", "UpdateStatus",
			"Jumpstarter is not ready: name=%s namespace=%s: %s",
			js.Name, js.Namespace, readyMessage)
	}

	// Emit transition events only after the status update succeeds.
	if emitReconcileFailed {
		r.emitEventf(js, nil, corev1.EventTypeWarning, "ReconcileFailed", "UpdateStatus",
			"Jumpstarter reconcile failed: name=%s namespace=%s: %v", js.Name, js.Namespace, reconcileErr)
	}
	if emitServiceMonitorCRDMissing {
		r.emitEventf(js, nil, corev1.EventTypeWarning, "ServiceMonitorCRDMissing", "UpdateStatus",
			"monitoring.coreos.com/v1 ServiceMonitor CRD is not installed; Prometheus autodiscovery is inactive")
	}

	log.V(1).Info("Status updated", "ready", allReady)
	return nil
}

// setReconciledCondition sets Reconciled from the reconcile's error and
// reports whether it has just turned False, which is when the ReconcileFailed
// event is emitted.
func setReconciledCondition(js *operatorv1alpha1.Jumpstarter, reconcileErr error) bool {
	wasFailed := meta.IsStatusConditionFalse(js.Status.Conditions, operatorv1alpha1.ConditionTypeReconciled)
	switch {
	case reconcileErr == nil:
		setCondition(js, operatorv1alpha1.ConditionTypeReconciled, true,
			reasonReconcileSucceeded, "The operator applied the spec")
		return false
	case errors.IsConflict(reconcileErr):
		// An optimistic-concurrency conflict: a write raced a newer version of
		// an object, typically read from a cache that had not caught up.
		// controller-runtime retries after a short backoff and nothing is wrong, so
		// Reconciled keeps its value instead of flapping. A conflict anywhere
		// in a joined error defers the whole pass, and its retry reports any
		// other failure of the same pass.
		return false
	default:
		setCondition(js, operatorv1alpha1.ConditionTypeReconciled, false,
			reasonReconcileFailed, reconcileErr.Error())
		return !wasFailed
	}
}

// reconcileObservabilityStatus sets the informational observability conditions
// and reports which transition events should be emitted. Keeping it separate
// from updateStatus keeps that function's complexity within the lint threshold.
func reconcileObservabilityStatus(js *operatorv1alpha1.Jumpstarter, serviceMonitor serviceMonitorResult) bool {
	smReady, smReason, smMessage := serviceMonitor.condition()
	reasonChanged := setConditionAndReportReasonChange(
		js,
		operatorv1alpha1.ConditionTypeServiceMonitorReady,
		smReady,
		smReason,
		smMessage,
	)

	return smReason == serviceMonitorReasonCRDNotFound && reasonChanged
}

// setConditionAndReportReasonChange updates a condition and reports whether its
// reason changed. It snapshots the previous reason by value because
// meta.SetStatusCondition mutates existing conditions in place.
func setConditionAndReportReasonChange(js *operatorv1alpha1.Jumpstarter, conditionType string, ready bool, reason, message string) bool {
	prevReason := ""
	if previous := meta.FindStatusCondition(js.Status.Conditions, conditionType); previous != nil {
		prevReason = previous.Reason
	}
	setCondition(js, conditionType, ready, reason, message)
	return reason != prevReason
}

// checkCertManagerCRDs reports whether the cert-manager Issuer and Certificate
// CRDs are installed. It reads the CRDs, which SetupWithManager watches,
// instead of listing Issuers: an Issuer informer keeps serving its last list
// after the CRD is deleted, so a list from the cache reports a cert-manager
// that was removed under a running operator as installed.
func (r *JumpstarterReconciler) checkCertManagerCRDs(ctx context.Context) bool {
	for _, name := range certManagerCRDNames {
		crd := &metav1.PartialObjectMetadata{}
		crd.SetGroupVersionKind(apiextensionsv1.SchemeGroupVersion.WithKind("CustomResourceDefinition"))
		if err := r.Get(ctx, client.ObjectKey{Name: name}, crd); err != nil {
			if errors.IsNotFound(err) {
				return false
			}
			// Other errors (like RBAC): assume the CRDs exist so a transient
			// error does not report cert-manager as missing.
			logf.FromContext(ctx).V(1).Info("Error checking cert-manager CRDs", "crd", name, "error", err)
		}
	}
	return true
}

// checkIssuerReady checks if the configured issuer is ready
func (r *JumpstarterReconciler) checkIssuerReady(ctx context.Context, js *operatorv1alpha1.Jumpstarter) (bool, string) {
	var issuerName string
	var issuerKind string

	// Determine which issuer to check
	if js.Spec.CertManager.Server != nil && js.Spec.CertManager.Server.IssuerRef != nil {
		// External issuer
		issuerName = js.Spec.CertManager.Server.IssuerRef.Name
		issuerKind = js.Spec.CertManager.Server.IssuerRef.Kind
	} else {
		// Check if self-signed is enabled (default to true if not specified)
		selfSignedEnabled := true
		if js.Spec.CertManager.Server != nil && js.Spec.CertManager.Server.SelfSigned != nil {
			selfSignedEnabled = js.Spec.CertManager.Server.SelfSigned.Enabled
		}

		if !selfSignedEnabled {
			// Self-signed is disabled and no external issuer is configured
			return false, "no issuer configured: selfSigned.enabled is false and no external issuerRef provided"
		}

		// Self-signed CA issuer
		issuerName = js.Name + caIssuerSuffix
		issuerKind = "Issuer"
	}

	if issuerKind == "ClusterIssuer" {
		clusterIssuer := &certmanagerv1.ClusterIssuer{}
		err := r.Get(ctx, types.NamespacedName{Name: issuerName}, clusterIssuer)
		if err != nil {
			if errors.IsNotFound(err) {
				return false, fmt.Sprintf("ClusterIssuer %s not found", issuerName)
			}
			return false, fmt.Sprintf("Error getting ClusterIssuer %s: %v", issuerName, err)
		}
		// Check Ready condition
		for _, cond := range clusterIssuer.Status.Conditions {
			if cond.Type == certmanagerv1.IssuerConditionReady {
				if cond.Status == "True" {
					return true, fmt.Sprintf("ClusterIssuer %s is ready", issuerName)
				}
				return false, fmt.Sprintf("ClusterIssuer %s not ready: %s", issuerName, cond.Message)
			}
		}
		return false, fmt.Sprintf("ClusterIssuer %s has no Ready condition", issuerName)
	}

	// Namespaced Issuer
	issuer := &certmanagerv1.Issuer{}
	err := r.Get(ctx, types.NamespacedName{Name: issuerName, Namespace: js.Namespace}, issuer)
	if err != nil {
		if errors.IsNotFound(err) {
			return false, fmt.Sprintf("Issuer %s not found", issuerName)
		}
		return false, fmt.Sprintf("Error getting Issuer %s: %v", issuerName, err)
	}
	// Check Ready condition
	for _, cond := range issuer.Status.Conditions {
		if cond.Type == certmanagerv1.IssuerConditionReady {
			if cond.Status == "True" {
				return true, fmt.Sprintf("Issuer %s is ready", issuerName)
			}
			return false, fmt.Sprintf("Issuer %s not ready: %s", issuerName, cond.Message)
		}
	}
	return false, fmt.Sprintf("Issuer %s has no Ready condition", issuerName)
}

// checkControllerCertificateReady checks if the controller TLS certificate secret exists
func (r *JumpstarterReconciler) checkControllerCertificateReady(ctx context.Context, js *operatorv1alpha1.Jumpstarter) (bool, string) {
	secretName := GetControllerCertSecretName(js)
	secret := &corev1.Secret{}
	err := r.Get(ctx, types.NamespacedName{Name: secretName, Namespace: js.Namespace}, secret)
	if err != nil {
		if errors.IsNotFound(err) {
			return false, fmt.Sprintf("Controller TLS secret %s not found (certificate pending)", secretName)
		}
		return false, fmt.Sprintf("Error getting controller TLS secret: %v", err)
	}

	// Check if secret has tls.crt and tls.key
	if _, ok := secret.Data["tls.crt"]; !ok {
		return false, fmt.Sprintf("Controller TLS secret %s missing tls.crt", secretName)
	}
	if _, ok := secret.Data["tls.key"]; !ok {
		return false, fmt.Sprintf("Controller TLS secret %s missing tls.key", secretName)
	}

	return true, fmt.Sprintf("Controller TLS certificate ready (secret %s)", secretName)
}

// checkRouterCertificatesReady checks if all router TLS certificate secrets exist
func (r *JumpstarterReconciler) checkRouterCertificatesReady(ctx context.Context, js *operatorv1alpha1.Jumpstarter) (bool, string) {
	log := logf.FromContext(ctx)
	allReady := true
	var notReadyRouters []int32

	for i := int32(0); i < routerReplicas(&js.Spec.Routers); i++ {
		secretName := GetRouterCertSecretName(js, i)
		secret := &corev1.Secret{}
		err := r.Get(ctx, types.NamespacedName{Name: secretName, Namespace: js.Namespace}, secret)
		if err != nil {
			if errors.IsNotFound(err) {
				// Secret doesn't exist yet - mark as not ready
				allReady = false
				notReadyRouters = append(notReadyRouters, i)
				continue
			}
			// Other API errors (RBAC, transient issues) should be logged
			log.Error(err, "Failed to get router TLS secret",
				"secretName", secretName,
				"namespace", js.Namespace,
				"routerIndex", i)
			allReady = false
			notReadyRouters = append(notReadyRouters, i)
			continue
		}

		// Check if secret has tls.crt and tls.key
		if _, ok := secret.Data["tls.crt"]; !ok {
			allReady = false
			notReadyRouters = append(notReadyRouters, i)
			continue
		}
		if _, ok := secret.Data["tls.key"]; !ok {
			allReady = false
			notReadyRouters = append(notReadyRouters, i)
		}
	}

	if allReady {
		return true, fmt.Sprintf("All %d router TLS certificates ready", routerReplicas(&js.Spec.Routers))
	}
	return false, fmt.Sprintf("Router TLS certificates pending for replicas: %v", notReadyRouters)
}

// checkControllerDeploymentReady checks if the controller deployment is available.
// When spec.controller.replicas == 0 the deployment is intentionally suspended and
// is reported as ready (true) with a "Suspended" reason.
func (r *JumpstarterReconciler) checkControllerDeploymentReady(ctx context.Context, js *operatorv1alpha1.Jumpstarter) (bool, string) {
	if controllerReplicas(&js.Spec.Controller) == 0 {
		return true, "Controller deployment suspended (replicas: 0)"
	}

	deploymentName := fmt.Sprintf("%s-controller", js.Name)
	deployment := &appsv1.Deployment{}
	err := r.Get(ctx, types.NamespacedName{Name: deploymentName, Namespace: js.Namespace}, deployment)
	if err != nil {
		if errors.IsNotFound(err) {
			return false, fmt.Sprintf("Controller deployment %s not found", deploymentName)
		}
		return false, fmt.Sprintf("Error getting controller deployment: %v", err)
	}

	// Check Available condition
	for _, cond := range deployment.Status.Conditions {
		if cond.Type == appsv1.DeploymentAvailable {
			if cond.Status == corev1.ConditionTrue {
				return true, fmt.Sprintf("Controller deployment %s is available", deploymentName)
			}
			return false, fmt.Sprintf("Controller deployment %s not available: %s", deploymentName, cond.Message)
		}
	}

	return false, fmt.Sprintf("Controller deployment %s has no Available condition", deploymentName)
}

// checkRouterDeploymentsReady checks if all router deployments are available.
// When spec.routers.replicas == 0 all routers are intentionally suspended and
// are reported as ready (true) with a "Suspended" reason.
func (r *JumpstarterReconciler) checkRouterDeploymentsReady(ctx context.Context, js *operatorv1alpha1.Jumpstarter) (bool, string) {
	nRouters := routerReplicas(&js.Spec.Routers)

	if nRouters == 0 {
		return true, "Router deployments suspended (replicas: 0)"
	}

	log := logf.FromContext(ctx)
	allReady := true
	var notReadyRouters []int32

	for i := range nRouters {
		deploymentName := fmt.Sprintf("%s-router-%d", js.Name, i)
		deployment := &appsv1.Deployment{}
		err := r.Get(ctx, types.NamespacedName{Name: deploymentName, Namespace: js.Namespace}, deployment)
		if err != nil {
			if errors.IsNotFound(err) {
				// Deployment doesn't exist yet - mark as not ready
				allReady = false
				notReadyRouters = append(notReadyRouters, i)
				continue
			}
			// Other API errors (RBAC, transient issues) should be logged
			log.Error(err, "Failed to get router deployment",
				"deploymentName", deploymentName,
				"namespace", js.Namespace,
				"routerIndex", i)
			allReady = false
			notReadyRouters = append(notReadyRouters, i)
			continue
		}

		// Check Available condition
		available := false
		for _, cond := range deployment.Status.Conditions {
			if cond.Type == appsv1.DeploymentAvailable && cond.Status == corev1.ConditionTrue {
				available = true
				break
			}
		}
		if !available {
			allReady = false
			notReadyRouters = append(notReadyRouters, i)
		}
	}

	if allReady {
		return true, fmt.Sprintf("All %d router deployments available", nRouters)
	}
	return false, fmt.Sprintf("Router deployments not available for replicas: %v", notReadyRouters)
}

// setCondition sets a condition on the Jumpstarter status
func setCondition(js *operatorv1alpha1.Jumpstarter, conditionType string, status bool, reason, message string) {
	conditionStatus := metav1.ConditionFalse
	if status {
		conditionStatus = metav1.ConditionTrue
	}

	meta.SetStatusCondition(&js.Status.Conditions, metav1.Condition{
		Type:               conditionType,
		Status:             conditionStatus,
		Reason:             reason,
		Message:            message,
		ObservedGeneration: js.Generation,
	})
}

// conditionReason returns the appropriate reason based on the status
func conditionReason(status bool, trueReason, falseReason string) string {
	if status {
		return trueReason
	}
	return falseReason
}

// conditionMessage returns the appropriate message based on the status
func conditionMessage(status bool, trueMessage, falseMessage string) string {
	if status {
		return trueMessage
	}
	return falseMessage
}

// checkExporterSetControllersReady checks if all enabled ExporterSet provisioner
// controller deployments are available. Provisioners with replicas == 0 are treated
// as intentionally suspended and do not block readiness.
func (r *JumpstarterReconciler) checkExporterSetControllersReady(ctx context.Context, js *operatorv1alpha1.Jumpstarter) (bool, string) {
	log := logf.FromContext(ctx)
	allReady := true
	var notReady []string

	for _, prov := range js.Spec.ExporterSets.Provisioners {
		enabled := prov.Enabled == nil || *prov.Enabled
		if !enabled {
			continue
		}

		// A provisioner with replicas == 0 is intentionally suspended; skip readiness check.
		if prov.Replicas != nil && *prov.Replicas == 0 {
			continue
		}

		sanitized := sanitizeProvisionerName(prov.Name)
		deploymentName := fmt.Sprintf("%s-exporterset-%s", js.Name, sanitized)
		deployment := &appsv1.Deployment{}
		err := r.Get(ctx, types.NamespacedName{Name: deploymentName, Namespace: js.Namespace}, deployment)
		if err != nil {
			if errors.IsNotFound(err) {
				allReady = false
				notReady = append(notReady, prov.Name)
				continue
			}
			log.Error(err, "Failed to get ExporterSet controller deployment",
				"deploymentName", deploymentName, "provisioner", prov.Name)
			allReady = false
			notReady = append(notReady, prov.Name)
			continue
		}

		available := false
		for _, cond := range deployment.Status.Conditions {
			if cond.Type == appsv1.DeploymentAvailable && cond.Status == corev1.ConditionTrue {
				available = true
				break
			}
		}
		if !available {
			allReady = false
			notReady = append(notReady, prov.Name)
		}
	}

	if allReady {
		return true, "All ExporterSet controller deployments are available"
	}
	return false, fmt.Sprintf("ExporterSet controller deployments not available for provisioners: %v", notReady)
}

// checkTelemetryDeploymentReady checks if the telemetry deployment is available.
// When spec.telemetry.replicas == 0 the deployment is intentionally suspended and
// is reported as ready (true) with a "Suspended" reason.
func (r *JumpstarterReconciler) checkTelemetryDeploymentReady(ctx context.Context, js *operatorv1alpha1.Jumpstarter) (bool, string) {
	if js.Spec.Telemetry != nil && telemetryReplicas(js.Spec.Telemetry) == 0 {
		return true, "Telemetry deployment suspended (replicas: 0)"
	}

	log := logf.FromContext(ctx)
	deploymentName := fmt.Sprintf("%s-telemetry", js.Name)
	deployment := &appsv1.Deployment{}
	err := r.Get(ctx, types.NamespacedName{Name: deploymentName, Namespace: js.Namespace}, deployment)
	if err != nil {
		if errors.IsNotFound(err) {
			return false, fmt.Sprintf("Telemetry deployment %s not found", deploymentName)
		}
		log.Error(err, "failed to get telemetry deployment", "deployment", deploymentName)
		return false, "error querying telemetry deployment; check operator logs for details"
	}

	for _, cond := range deployment.Status.Conditions {
		if cond.Type == appsv1.DeploymentAvailable {
			if cond.Status == corev1.ConditionTrue {
				return true, fmt.Sprintf("Telemetry deployment %s is available", deploymentName)
			}
			return false, fmt.Sprintf("Telemetry deployment %s not available: %s", deploymentName, cond.Message)
		}
	}

	return false, fmt.Sprintf("Telemetry deployment %s has no Available condition", deploymentName)
}

// hasEnabledProvisioners returns true if at least one provisioner is enabled and
// has replicas > 0 (i.e. not suspended), meaning readiness should be checked.
func hasEnabledProvisioners(provisioners []operatorv1alpha1.ProvisionerConfig) bool {
	for _, p := range provisioners {
		if p.Enabled != nil && !*p.Enabled {
			continue
		}
		if p.Replicas != nil && *p.Replicas == 0 {
			continue
		}
		return true
	}
	return false
}

// exporterSetControllersIdleState returns the condition reason and message when no ExporterSet
// provisioners are actively running (all disabled and/or suspended via replicas: 0).
func exporterSetControllersIdleState(provisioners []operatorv1alpha1.ProvisionerConfig) (reason, message string) {
	if len(provisioners) == 0 {
		return "Disabled", "No ExporterSet provisioners configured"
	}

	hasEnabled := false
	hasSuspended := false
	hasDisabled := false

	for _, p := range provisioners {
		if p.Enabled != nil && !*p.Enabled {
			hasDisabled = true
			continue
		}
		if p.Replicas != nil && *p.Replicas == 0 {
			hasSuspended = true
			continue
		}
		hasEnabled = true
	}

	if hasEnabled {
		return "", ""
	}
	if hasSuspended && !hasDisabled {
		return "Suspended", "All ExporterSet provisioners are suspended (replicas: 0)"
	}
	if hasDisabled && !hasSuspended {
		return "Disabled", "All ExporterSet provisioners are disabled"
	}
	return "NotRunning", "All ExporterSet provisioners are suspended or disabled"
}
