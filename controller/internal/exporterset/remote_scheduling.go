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
	"time"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	virtualtargetv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/virtualtarget/v1alpha1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/log"
)

const (
	remoteSchedulingPollInterval = 15 * time.Second
	remoteSchedulingTimeout      = 5 * time.Second
)

type remoteSchedulingObserver interface {
	// RemoteSchedulingFailure returns a user-visible diagnostic for a known scheduling failure.
	RemoteSchedulingFailure(
		context.Context,
		*virtualtargetv1alpha1.VirtualTargetClass,
		map[string]any,
		[]jumpstarterdevv1alpha1.Exporter,
	) (string, error)
}

func (r *ExporterSetReconciler) reconcileRemoteScheduling(
	ctx context.Context,
	es *virtualtargetv1alpha1.ExporterSet,
	vtc *virtualtargetv1alpha1.VirtualTargetClass,
	parameters map[string]any,
	exporters []jumpstarterdevv1alpha1.Exporter,
) time.Duration {
	conditionType := string(virtualtargetv1alpha1.ExporterSetConditionRemoteSchedulingFailed)
	observer, ok := r.Provisioner.(remoteSchedulingObserver)
	if !ok {
		meta.RemoveStatusCondition(&es.Status.Conditions, conditionType)
		return 0
	}

	condition := metav1.Condition{
		Type:               conditionType,
		Status:             metav1.ConditionFalse,
		ObservedGeneration: es.Generation,
		Reason:             "NoSchedulingFailures",
		Message:            "No remote scheduling failures observed",
	}
	if len(exporters) == 0 {
		meta.SetStatusCondition(&es.Status.Conditions, condition)
		return 0
	}

	readCtx, cancel := context.WithTimeout(ctx, remoteSchedulingTimeout)
	defer cancel()
	message, err := observer.RemoteSchedulingFailure(readCtx, vtc, parameters, exporters)
	switch {
	case message != "":
		condition.Status = metav1.ConditionTrue
		condition.Reason = "SchedulingBlocked"
		condition.Message = message
	case err != nil:
		log.FromContext(ctx).Error(err, "unable to read remote scheduling status")
		condition.Status = metav1.ConditionUnknown
		condition.Reason = "RemoteStatusUnavailable"
		condition.Message = "Unable to read remote scheduling status"
	}
	meta.SetStatusCondition(&es.Status.Conditions, condition)

	// Remote VMI changes do not enqueue the management cluster's ExporterSet.
	return remoteSchedulingPollInterval
}
