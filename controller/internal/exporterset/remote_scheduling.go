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

package exporterset

import (
	"context"
	"fmt"
	"time"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	virtualtargetv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/virtualtarget/v1alpha1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/builder"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/event"
	"sigs.k8s.io/controller-runtime/pkg/handler"
	"sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/controller-runtime/pkg/predicate"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"
)

const (
	remoteSchedulingPollInterval = 15 * time.Second
	remoteSchedulingTimeout      = 5 * time.Second
)

// RemoteSchedulingObserver is implemented by provisioners whose guests are
// scheduled by a target cluster that the management cluster does not watch.
type RemoteSchedulingObserver interface {
	Name() string
	// RemoteSchedulingFailure returns a user-visible diagnostic for a known
	// scheduling failure of one of the exporters' guests, or "" when there is none.
	RemoteSchedulingFailure(
		context.Context,
		*virtualtargetv1alpha1.VirtualTargetClass,
		map[string]any,
		[]jumpstarterdevv1alpha1.Exporter,
	) (string, error)
}

// RemoteSchedulingReconciler keeps the RemoteSchedulingFailed condition of
// ExporterSets current by polling the target cluster. It is a controller of its
// own so that a slow or unreachable target cluster delays only this condition,
// never the scaling and cleanup done by ExporterSetReconciler.
type RemoteSchedulingReconciler struct {
	client.Client
	Observer RemoteSchedulingObserver
}

func (r *RemoteSchedulingReconciler) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	logger := log.FromContext(ctx)

	var es virtualtargetv1alpha1.ExporterSet
	if err := r.Get(ctx, req.NamespacedName, &es); err != nil {
		return ctrl.Result{}, client.IgnoreNotFound(err)
	}
	if !es.DeletionTimestamp.IsZero() {
		return ctrl.Result{}, nil
	}
	conditionType := string(virtualtargetv1alpha1.ExporterSetConditionRemoteSchedulingFailed)
	var vtc virtualtargetv1alpha1.VirtualTargetClass
	vtcKey := client.ObjectKey{Namespace: es.Namespace, Name: es.Spec.VirtualTargetClassName}
	if err := r.Get(ctx, vtcKey, &vtc); err != nil {
		if !apierrors.IsNotFound(err) {
			return ctrl.Result{}, err
		}
		// ExporterSetReconciler reports a missing class; remove any stale
		// scheduling diagnosis while the class is absent.
		if !meta.RemoveStatusCondition(&es.Status.Conditions, conditionType) {
			return ctrl.Result{}, nil
		}
		if err := r.Status().Update(ctx, &es); err != nil {
			return requeueConflict(logger, err)
		}
		return ctrl.Result{}, nil
	}

	if vtc.Spec.Provisioner != r.Observer.Name() {
		// The set's class, or the class's provisioner, can change to one that
		// does not report this condition.
		if !meta.RemoveStatusCondition(&es.Status.Conditions, conditionType) {
			return ctrl.Result{}, nil
		}
		if err := r.Status().Update(ctx, &es); err != nil {
			return requeueConflict(logger, err)
		}
		return ctrl.Result{}, nil
	}

	exporters, err := listOwnedExporters(ctx, r.Client, &es)
	if err != nil {
		return ctrl.Result{}, err
	}
	condition := metav1.Condition{
		Type:               conditionType,
		Status:             metav1.ConditionFalse,
		ObservedGeneration: es.Generation,
		Reason:             "NoSchedulingFailures",
		Message:            "No remote scheduling failures observed",
	}
	var readErr error
	var requeueAfter time.Duration
	if len(exporters) > 0 {
		parameters, err := deepMergeParameters(vtc.Spec.Parameters, es.Spec.Parameters)
		if err != nil {
			return ctrl.Result{}, fmt.Errorf("unable to merge parameters: %w", err)
		}
		readCtx, cancel := context.WithTimeout(ctx, remoteSchedulingTimeout)
		var message string
		message, readErr = r.Observer.RemoteSchedulingFailure(readCtx, &vtc, parameters, exporters)
		cancel()
		switch {
		case readErr != nil:
			condition.Status = metav1.ConditionUnknown
			condition.Reason = "RemoteStatusUnavailable"
			condition.Message = "Unable to read remote scheduling status"
		case message != "":
			condition.Status = metav1.ConditionTrue
			condition.Reason = "SchedulingBlocked"
			condition.Message = message
		}
		// Changes on the target cluster do not enqueue the ExporterSet.
		requeueAfter = remoteSchedulingPollInterval
	}

	// An unchanged observation costs no status write and no log line.
	if !meta.SetStatusCondition(&es.Status.Conditions, condition) {
		return ctrl.Result{RequeueAfter: requeueAfter}, nil
	}
	if readErr != nil {
		logger.Error(readErr, "unable to read remote scheduling status")
	}
	if err := r.Status().Update(ctx, &es); err != nil {
		return requeueConflict(logger, err)
	}
	return ctrl.Result{RequeueAfter: requeueAfter}, nil
}

func (r *RemoteSchedulingReconciler) SetupWithManager(mgr ctrl.Manager) error {
	return ctrl.NewControllerManagedBy(mgr).
		// Status writes, this controller's included, call for no new observation.
		For(&virtualtargetv1alpha1.ExporterSet{}, builder.WithPredicates(predicate.GenerationChangedPredicate{})).
		// Polling starts with a set's first exporter and stops after its last.
		Owns(&jumpstarterdevv1alpha1.Exporter{}, builder.WithPredicates(predicate.Funcs{
			UpdateFunc: func(event.UpdateEvent) bool { return false },
		})).
		// Class creation, deletion, or updates restart or clear observation.
		Watches(
			&virtualtargetv1alpha1.VirtualTargetClass{},
			handler.EnqueueRequestsFromMapFunc(func(ctx context.Context, obj client.Object) []reconcile.Request {
				return findExporterSetsForVTC(ctx, r.Client, obj)
			}),
		).
		Named("exporterset-remote-scheduling").
		Complete(r)
}
