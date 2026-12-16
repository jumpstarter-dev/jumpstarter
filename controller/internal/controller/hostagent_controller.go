/*
Copyright 2026 The Jumpstarter Authors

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

package controller

import (
	"context"
	"fmt"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/equality"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/client-go/tools/record"
	ctrl "sigs.k8s.io/controller-runtime"
	kclient "sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/log"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/oidc"
)

// HostAgentReconciler mints and keeps the two credentials of a HostAgent
// (JEP-0021): the agent's own token, and the dial credential a provisioner
// presents to open sessions to it. The agent-reported status fields and the
// Connected condition are written by HostAgentService, not here.
type HostAgentReconciler struct {
	kclient.Client
	Scheme   *runtime.Scheme
	Signer   *oidc.Signer
	Recorder record.EventRecorder
}

// +kubebuilder:rbac:groups=jumpstarter.dev,resources=hostagents,verbs=get;list;watch;create;update;patch;delete
// +kubebuilder:rbac:groups=jumpstarter.dev,resources=hostagents/status,verbs=get;update;patch
// +kubebuilder:rbac:groups=jumpstarter.dev,resources=hostagents/finalizers,verbs=update

// Reconcile ensures both credential Secrets exist and the status points at
// them and at the controller endpoint.
func (r *HostAgentReconciler) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	logger := log.FromContext(ctx)

	var agent jumpstarterdevv1alpha1.HostAgent
	if err := r.Get(ctx, req.NamespacedName, &agent); err != nil {
		return ctrl.Result{}, kclient.IgnoreNotFound(
			fmt.Errorf("Reconcile: failed to get host agent: %w", err),
		)
	}

	persisted := agent.DeepCopy()
	prevCredential := agent.Status.Credential

	secret, expiry, err := ensureSecret(ctx, kclient.ObjectKey{
		Name:      agent.CredentialSecretName(),
		Namespace: agent.Namespace,
	}, r.Client, r.Scheme, r.Signer, agent.InternalSubject(), &agent, nil)
	if err != nil {
		return RequeueConflict(logger, ctrl.Result{},
			fmt.Errorf("Reconcile: failed to prepare host agent credential: %w", err))
	}
	agent.Status.Credential = &corev1.LocalObjectReference{Name: secret.Name}
	if expiry.IsZero() {
		agent.Status.TokenExpiresAt = nil
	} else if agent.Status.TokenExpiresAt == nil || !agent.Status.TokenExpiresAt.Time.Equal(expiry) {
		agent.Status.TokenExpiresAt = &metav1.Time{Time: expiry}
	}

	dial, _, err := ensureSecret(ctx, kclient.ObjectKey{
		Name:      agent.DialCredentialSecretName(),
		Namespace: agent.Namespace,
	}, r.Client, r.Scheme, r.Signer, agent.DialSubject(), &agent, nil)
	if err != nil {
		return RequeueConflict(logger, ctrl.Result{},
			fmt.Errorf("Reconcile: failed to prepare host agent dial credential: %w", err))
	}
	agent.Status.DialCredential = &corev1.LocalObjectReference{Name: dial.Name}

	agent.Status.Endpoint = controllerEndpoint()

	if !equality.Semantic.DeepEqual(persisted.Status, agent.Status) {
		if err := r.Status().Patch(ctx, &agent, kclient.MergeFrom(persisted)); err != nil {
			return RequeueConflict(logger, ctrl.Result{}, err)
		}
	}

	if prevCredential == nil && agent.Status.Credential != nil && r.Recorder != nil {
		r.Recorder.Eventf(&agent, corev1.EventTypeNormal, "CredentialCreated",
			"Credential secret created for host agent: secret=%s", agent.Status.Credential.Name)
	}

	// Re-check periodically so a regenerated (expired) token is picked up.
	return ctrl.Result{RequeueAfter: tokenExpiryRequeueInterval}, nil
}

// SetupWithManager sets up the controller with the Manager.
func (r *HostAgentReconciler) SetupWithManager(mgr ctrl.Manager) error {
	return ctrl.NewControllerManagedBy(mgr).
		For(&jumpstarterdevv1alpha1.HostAgent{}).
		Owns(&corev1.Secret{}).
		Complete(r)
}
