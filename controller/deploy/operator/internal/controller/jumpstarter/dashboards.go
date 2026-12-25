/*
Copyright 2026.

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
	"slices"
	"strings"

	operatorv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/deploy/operator/api/v1alpha1"
	"k8s.io/apimachinery/pkg/api/equality"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	apimeta "k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	logf "sigs.k8s.io/controller-runtime/pkg/log"
)

const (
	persesGroup            = "perses.dev"
	persesVersion          = "v1alpha2"
	persesDashboardKind    = "PersesDashboard"
	persesDashboardCRDName = "persesdashboards.perses.dev"

	// persesOperatorMinimumVersion is the oldest perses-operator release that
	// serves perses.dev/v1alpha2 PersesDashboard. Releases up to v0.2.0 serve
	// v1alpha1 only, with the dashboard spec directly under spec and no
	// instanceSelector. Such clusters are reported as unsupported rather than
	// written with a second, incompatible shape: the CRD declares no conversion
	// webhook and upstream reconciles v1alpha2 only, so a v1alpha1 object would
	// not become a usable dashboard on any release.
	persesOperatorMinimumVersion = "v0.3.0"

	// dashboardLabel marks the generated dashboard for discovery.
	dashboardLabel = "jumpstarter.dev/dashboards"

	defaultPrometheusDatasource = "prometheus"
	defaultLokiDatasource       = "loki"
)

// dashboardsEnabled reports whether Perses dashboards are enabled. Unset means
// disabled; the CRD default is false.
func dashboardsEnabled(js *operatorv1alpha1.Jumpstarter) bool {
	if js.Spec.Telemetry == nil || js.Spec.Telemetry.Metrics.Dashboards == nil {
		return false
	}
	return *js.Spec.Telemetry.Metrics.Dashboards
}

// persesInstanceSelector returns the label selector used for the Perses
// instance and datasource CRs.
func persesInstanceSelector(js *operatorv1alpha1.Jumpstarter) map[string]string {
	if js.Spec.Telemetry == nil {
		return nil
	}
	return js.Spec.Telemetry.Metrics.PersesInstanceSelector
}

// persesDashboardName returns the dashboard name for a Jumpstarter CR.
func persesDashboardName(js *operatorv1alpha1.Jumpstarter) string {
	return fmt.Sprintf("%s-overview", js.Name)
}

// persesDashboardLabels returns the labels shared by the generated dashboard.
// User-supplied labels are applied first so they cannot override the stable
// selector label.
func persesDashboardLabels(js *operatorv1alpha1.Jumpstarter) map[string]string {
	labels := make(map[string]string, 4)
	if js.Spec.Telemetry != nil {
		maps.Copy(labels, js.Spec.Telemetry.Metrics.DashboardLabels)
	}
	labels["app.kubernetes.io/name"] = "jumpstarter"
	labels["app.kubernetes.io/instance"] = js.Name
	labels[dashboardLabel] = "true"
	return labels
}

// prometheusDatasourceName returns the Prometheus datasource name used by the
// generated dashboard and variables.
func prometheusDatasourceName(js *operatorv1alpha1.Jumpstarter) string {
	if js.Spec.Telemetry != nil && js.Spec.Telemetry.Metrics.PrometheusDatasource != "" {
		return js.Spec.Telemetry.Metrics.PrometheusDatasource
	}
	return defaultPrometheusDatasource
}

// lokiDatasourceName returns the Loki datasource name used by the generated
// log panel.
func lokiDatasourceName(js *operatorv1alpha1.Jumpstarter) string {
	if js.Spec.Telemetry != nil && js.Spec.Telemetry.Metrics.LokiDatasource != "" {
		return js.Spec.Telemetry.Metrics.LokiDatasource
	}
	return defaultLokiDatasource
}

// persesDashboardCRDAvailable reports whether perses.dev/v1alpha2 serves the
// PersesDashboard kind. When it does not, servedVersions lists the versions the
// installed persesdashboards.perses.dev CRD serves, so callers can tell an
// absent CRD from an older perses-operator release that serves v1alpha1 only.
func (r *JumpstarterReconciler) persesDashboardCRDAvailable(ctx context.Context) (bool, []string, error) {
	list := &unstructured.UnstructuredList{}
	list.SetGroupVersionKind(schema.GroupVersionKind{
		Group: persesGroup, Version: persesVersion, Kind: persesDashboardKind + "List",
	})
	if err := r.List(ctx, list, client.Limit(1)); err != nil {
		// NotFound means the API was removed after the RESTMapper resolved it;
		// treat it like an absent CRD instead of a reconcile failure.
		if apimeta.IsNoMatchError(err) || apierrors.IsNotFound(err) {
			served, versionErr := r.servedPersesDashboardVersions(ctx)
			if versionErr != nil {
				return false, nil, versionErr
			}
			return false, served, nil
		}
		return false, nil, err
	}
	return true, nil, nil
}

// servedPersesDashboardVersions returns the served versions recorded in the
// installed persesdashboards.perses.dev CRD, sorted, or nil when the CRD is
// absent.
//
// The CRD is read as an unstructured object with an explicit GVK. The manager
// scheme does not register apiextensions.k8s.io/v1, so a typed Get would fail
// with an unregistered-type error before it could ever report NotFound, and
// the condition would read "failed to detect" instead of "not installed".
// Unstructured reads also bypass the cache, so probing for a CRD does not
// start a cluster-wide CRD informer.
func (r *JumpstarterReconciler) servedPersesDashboardVersions(ctx context.Context) ([]string, error) {
	crd := &unstructured.Unstructured{}
	crd.SetGroupVersionKind(schema.GroupVersionKind{
		Group: "apiextensions.k8s.io", Version: "v1", Kind: "CustomResourceDefinition",
	})
	err := r.Get(ctx, types.NamespacedName{Name: persesDashboardCRDName}, crd)
	if apierrors.IsNotFound(err) {
		return nil, nil
	}
	if err != nil {
		return nil, fmt.Errorf("get %s: %w", persesDashboardCRDName, err)
	}

	entries, found, err := unstructured.NestedSlice(crd.Object, "spec", "versions")
	if err != nil {
		return nil, fmt.Errorf("read %s versions: %w", persesDashboardCRDName, err)
	}
	if !found {
		return nil, nil
	}

	served := make([]string, 0, len(entries))
	for _, entry := range entries {
		version, ok := entry.(map[string]any)
		if !ok {
			return nil, fmt.Errorf(
				"read %s versions: unexpected entry of type %T", persesDashboardCRDName, entry)
		}
		if isServed, _ := version["served"].(bool); !isServed {
			continue
		}
		name, ok := version["name"].(string)
		if !ok {
			return nil, fmt.Errorf(
				"read %s versions: served entry has no name", persesDashboardCRDName)
		}
		served = append(served, name)
	}
	slices.Sort(served)
	return served, nil
}

// dashboardCRDUnavailableMessage explains why the PersesDashboard API cannot be
// used. A legacy perses-operator that serves v1alpha1 only is named explicitly
// so the fix (upgrade the operator) is obvious from the condition message.
func dashboardCRDUnavailableMessage(servedVersions []string) string {
	if len(servedVersions) == 0 {
		return fmt.Sprintf(
			"perses.dev/%s PersesDashboard CRD is not installed; install perses-operator %s or newer",
			persesVersion, persesOperatorMinimumVersion)
	}

	// The CRD advertises the version the operator writes, yet the list did not
	// resolve: the API exists but discovery has not caught up. Saying "not
	// installed" here sends the user to install something they already have.
	if slices.Contains(servedVersions, persesVersion) {
		return fmt.Sprintf(
			"perses.dev/%s is served by persesdashboards.perses.dev but is not discoverable; "+
				"check the CRD's Established condition and API discovery", persesVersion)
	}

	return fmt.Sprintf(
		"persesdashboards.perses.dev serves only %s; perses-operator %s or newer (perses.dev/%s) is required",
		strings.Join(servedVersions, ", "), persesOperatorMinimumVersion, persesVersion)
}

// desiredPersesDashboard returns the overview dashboard for a Jumpstarter CR.
// The datasource selector lives inside each query plugin spec and references
// the configured global/project datasource by name; no dashboard-level
// datasources map is emitted.
func desiredPersesDashboard(js *operatorv1alpha1.Jumpstarter) *unstructured.Unstructured {
	dashboard := &unstructured.Unstructured{}
	dashboard.SetGroupVersionKind(schema.GroupVersionKind{
		Group: persesGroup, Version: persesVersion, Kind: persesDashboardKind,
	})
	dashboard.SetName(persesDashboardName(js))
	dashboard.SetNamespace(js.Namespace)
	dashboard.SetLabels(persesDashboardLabels(js))

	prometheusDatasource := prometheusDatasourceName(js)
	lokiDatasource := lokiDatasourceName(js)

	panels := map[string]any{}
	panelKeys := make([]string, 0, 10)
	addPanel := func(key, title, plugin string, queries ...any) {
		panels[key] = dashboardPanel(title, plugin, queries...)
		panelKeys = append(panelKeys, key)
	}

	addPanel("operationFailureRate", "Operation failure rate", "TimeSeriesChart",
		prometheusQuery(`(
  sum by (exporter, operation) (
    rate(jumpstarter_operations_total{result="failure", exporter=~"$exporter", driver_type=~"$driver_type", namespace=~"$namespace"}[5m])
  )
  or
  0 * sum by (exporter, operation) (
    rate(jumpstarter_operations_total{exporter=~"$exporter", driver_type=~"$driver_type", namespace=~"$namespace"}[5m])
  )
)
/
sum by (exporter, operation) (
  rate(jumpstarter_operations_total{exporter=~"$exporter", driver_type=~"$driver_type", namespace=~"$namespace"}[5m])
)`, prometheusDatasource))
	addPanel("operationDurationP95", "Operation duration p95", "TimeSeriesChart",
		prometheusQuery(`histogram_quantile(0.95,
  sum by (operation, le) (
    rate(jumpstarter_operation_duration_seconds_bucket{exporter=~"$exporter", driver_type=~"$driver_type", namespace=~"$namespace"}[5m])
  )
)`, prometheusDatasource))
	addPanel("operationErrors", "Errors by type", "TimeSeriesChart",
		prometheusQuery(`sum by (exporter, error_type) (
  increase(jumpstarter_operation_errors_total{exporter=~"$exporter", driver_type=~"$driver_type", namespace=~"$namespace"}[5m])
)`, prometheusDatasource))
	addPanel("activeSessions", "Active sessions", "TimeSeriesChart",
		prometheusQuery(`sum by (exporter) (jumpstarter_active_sessions{exporter=~"$exporter", namespace=~"$namespace"})`, prometheusDatasource))
	addPanel("streamThroughput", "Stream throughput", "TimeSeriesChart",
		prometheusQuery(`sum by (exporter, direction) (
  rate(jumpstarter_stream_bytes_total{exporter=~"$exporter", driver_type=~"$driver_type", namespace=~"$namespace"}[5m])
)`, prometheusDatasource))
	addPanel("leaseAcquisitions", "Lease acquisitions", "TimeSeriesChart",
		prometheusQuery(`sum by (result) (
  rate(jumpstarter_lease_acquisitions_total{namespace=~"$namespace"}[5m])
)`, prometheusDatasource))
	addPanel("topExporters", "Top exporters by operations", "TimeSeriesChart",
		prometheusQuery(`topk(5, sum by (exporter) (
  rate(jumpstarter_operations_total{exporter=~"$exporter", driver_type=~"$driver_type", namespace=~"$namespace"}[1h])
))`, prometheusDatasource))
	addPanel("telemetryDrops", "Telemetry drops", "TimeSeriesChart",
		prometheusQuery(`increase(jumpstarter_telemetry_dropped_total{namespace=~"$namespace"}[5m])`, prometheusDatasource))
	addPanel("scrapeTimeouts", "Scrape timeouts", "TimeSeriesChart",
		prometheusQuery(`topk(10, sum by (exporter) (
  increase(jumpstarter_scrape_timeouts_total{exporter=~"$exporter", namespace=~"$namespace"}[30m])
))`, prometheusDatasource))
	addPanel("leaseLogs", "Lease logs", "LogsTable",
		lokiQuery(`{component="exporter"} | json | lease_id="$lease_id"`, lokiDatasource))

	variables := []any{
		// Defaulting to this deployment's namespace keeps a dashboard served from
		// a shared Prometheus from mixing in other deployments. It is a list
		// variable rather than a fixed matcher, so the selection can be widened.
		prometheusListVariable("namespace", "namespace", prometheusDatasource, js.Namespace),
		prometheusListVariable("exporter", "exporter", prometheusDatasource),
		prometheusListVariable("driver_type", "driver_type", prometheusDatasource),
		textVariable("lease_id"),
	}

	dashboard.Object["spec"] = map[string]any{
		"instanceSelector": map[string]any{
			"matchLabels": toInterfaceMap(persesInstanceSelector(js)),
		},
		"config": map[string]any{
			"display": map[string]any{
				"name":        "Jumpstarter Overview",
				"description": "Controller, router, exporter, and telemetry health.",
			},
			"duration":        "1h",
			"refreshInterval": "30s",
			"variables":       variables,
			"panels":          panels,
			"layouts": []any{
				dashboardLayout(panelKeys, 2, 6, 4),
			},
		},
	}
	return dashboard
}

// dashboardPanel builds one Perses panel.
func dashboardPanel(title, pluginKind string, queries ...any) map[string]any {
	return map[string]any{
		"kind": "Panel",
		"spec": map[string]any{
			"display": map[string]any{"name": title},
			"plugin":  map[string]any{"kind": pluginKind, "spec": map[string]any{}},
			"queries": queries,
		},
	}
}

// prometheusQuery builds a Prometheus time-series query with a datasource
// selector.
func prometheusQuery(query, datasource string) map[string]any {
	return map[string]any{
		"kind": "TimeSeriesQuery",
		"spec": map[string]any{
			"plugin": map[string]any{
				"kind": "PrometheusTimeSeriesQuery",
				"spec": map[string]any{
					"datasource": map[string]any{
						"kind": "PrometheusDatasource",
						"name": datasource,
					},
					"query": query,
				},
			},
		},
	}
}

// lokiQuery builds a Loki log query with a datasource selector.
func lokiQuery(query, datasource string) map[string]any {
	return map[string]any{
		"kind": "LogQuery",
		"spec": map[string]any{
			"plugin": map[string]any{
				"kind": "LokiLogQuery",
				"spec": map[string]any{
					"datasource": map[string]any{
						"kind": "LokiDatasource",
						"name": datasource,
					},
					"query": query,
				},
			},
		},
	}
}

// prometheusListVariable builds a list variable backed by a Prometheus
// datasource.
func prometheusListVariable(name, labelName, datasource string, defaultValue ...string) map[string]any {
	spec := map[string]any{
		"name":          name,
		"allowMultiple": true,
		"allowAllValue": true,
		"plugin": map[string]any{
			"kind": "PrometheusLabelValuesVariable",
			"spec": map[string]any{
				"datasource": map[string]any{
					"kind": "PrometheusDatasource",
					"name": datasource,
				},
				"labelName": labelName,
			},
		},
	}
	if len(defaultValue) > 0 {
		values := make([]any, 0, len(defaultValue))
		for _, value := range defaultValue {
			values = append(values, value)
		}
		spec["defaultValue"] = values
	}
	return map[string]any{"kind": "ListVariable", "spec": spec}
}

// textVariable builds a free-text variable.
func textVariable(name string) map[string]any {
	return map[string]any{
		"kind": "TextVariable",
		"spec": map[string]any{"name": name, "value": ""},
	}
}

// dashboardLayout builds a grid layout referencing every panel.
func dashboardLayout(keys []string, perRow, width, height int) map[string]any {
	items := make([]any, 0, len(keys))
	for i, key := range keys {
		items = append(items, map[string]any{
			"x":      int64((i % perRow) * width),
			"y":      int64((i / perRow) * height),
			"width":  int64(width),
			"height": int64(height),
			"content": map[string]any{
				"$ref": "#/spec/panels/" + key,
			},
		})
	}
	return map[string]any{
		"kind": "Grid",
		"spec": map[string]any{
			"display": map[string]any{"title": "Jumpstarter"},
			"items":   items,
		},
	}
}

// reconcilePersesDashboards creates, updates, or removes the overview
// dashboard.
func (r *JumpstarterReconciler) reconcilePersesDashboards(ctx context.Context, js *operatorv1alpha1.Jumpstarter) (integrationResult, error) {
	if !dashboardsEnabled(js) {
		result := integrationResult{
			reason:  serviceMonitorReasonDisabled,
			message: "Perses dashboards are disabled by spec.telemetry.metrics.dashboards",
		}
		if err := r.prunePersesDashboards(ctx, js, nil); err != nil {
			// The prune failed, so owned dashboards may still be served: report
			// the failure instead of a clean Disabled.
			return integrationResult{
				reason: serviceMonitorReasonFailed,
				message: fmt.Sprintf(
					"failed to remove Perses dashboards while they are disabled: %v",
					err,
				),
			}, fmt.Errorf("perses dashboards: %w", err)
		}
		return result, nil
	}

	if len(persesInstanceSelector(js)) == 0 {
		result := integrationResult{
			reason: serviceMonitorReasonNotConfigured,
			message: "dashboards are enabled but spec.telemetry.metrics.persesInstanceSelector is empty; " +
				"any generated dashboard was removed",
		}
		// Without a selector there is no instance to sync to, and a dashboard
		// left behind would keep syncing to the instance the spec no longer
		// names while the condition claims nothing is configured.
		if err := r.prunePersesDashboards(ctx, js, nil); err != nil {
			return integrationResult{
				reason: serviceMonitorReasonFailed,
				message: fmt.Sprintf(
					"failed to remove Perses dashboards after the instance selector was cleared: %v",
					err,
				),
			}, fmt.Errorf("perses dashboards: %w", err)
		}
		return result, nil
	}

	available, servedVersions, err := r.persesDashboardCRDAvailable(ctx)
	if err != nil {
		logf.FromContext(ctx).Error(err, "Failed to detect PersesDashboard CRD; leaving dashboards unchanged")
		return integrationResult{
			reason:  serviceMonitorReasonFailed,
			message: fmt.Sprintf("failed to detect PersesDashboard CRD: %v", err),
		}, fmt.Errorf("perses dashboard CRD detection: %w", err)
	}
	if !available {
		return integrationResult{
			reason:  serviceMonitorReasonCRDNotFound,
			message: dashboardCRDUnavailableMessage(servedVersions),
		}, nil
	}

	desired := desiredPersesDashboard(js)
	existing := &unstructured.Unstructured{}
	existing.SetGroupVersionKind(desired.GroupVersionKind())
	err = r.Get(ctx, types.NamespacedName{Name: desired.GetName(), Namespace: desired.GetNamespace()}, existing)
	switch {
	case apierrors.IsNotFound(err):
		if err := controllerutil.SetControllerReference(js, desired, r.Scheme); err != nil {
			return applyFailedDashboardResult(err), fmt.Errorf("set owner reference: %w", err)
		}
		if err := r.Create(ctx, desired); err != nil {
			return applyFailedDashboardResult(err), fmt.Errorf("create PersesDashboard %s: %w", desired.GetName(), err)
		}
		logf.FromContext(ctx).Info("Created PersesDashboard", "name", desired.GetName())
	case err != nil:
		return applyFailedDashboardResult(err), fmt.Errorf("get PersesDashboard %s: %w", desired.GetName(), err)
	default:
		if !existing.GetDeletionTimestamp().IsZero() {
			// The API server keeps returning the object while it terminates, and
			// this controller does not watch PersesDashboards, so nothing would
			// notice the delete completing. Fail the reconcile so the retry
			// recreates the dashboard once it is gone.
			return integrationResult{
				reason: serviceMonitorReasonFailed,
				message: fmt.Sprintf(
					"PersesDashboard %s is being deleted; waiting to recreate it", existing.GetName()),
			}, fmt.Errorf("PersesDashboard %s is being deleted", existing.GetName())
		}
		if err := ensureControlledBy(js, existing); err != nil {
			return applyFailedDashboardResult(err), fmt.Errorf("refusing to update PersesDashboard %s: %w", desired.GetName(), err)
		}
		if equality.Semantic.DeepEqual(existing.Object["spec"], desired.Object["spec"]) &&
			equality.Semantic.DeepEqual(existing.GetLabels(), desired.GetLabels()) {
			break
		}
		existing.Object["spec"] = desired.Object["spec"]
		existing.SetLabels(desired.GetLabels())
		if err := controllerutil.SetControllerReference(js, existing, r.Scheme); err != nil {
			return applyFailedDashboardResult(err), fmt.Errorf("set owner reference: %w", err)
		}
		if err := r.Update(ctx, existing); err != nil {
			return applyFailedDashboardResult(err), fmt.Errorf("update PersesDashboard %s: %w", desired.GetName(), err)
		}
		logf.FromContext(ctx).Info("Updated PersesDashboard", "name", desired.GetName())
	}

	desiredNames := map[string]struct{}{desired.GetName(): {}}
	if err := r.prunePersesDashboards(ctx, js, desiredNames); err != nil {
		return applyFailedDashboardResult(err), fmt.Errorf("prune Perses dashboards: %w", err)
	}
	return activeDashboardResult(), nil
}

func activeDashboardResult() integrationResult {
	return integrationResult{
		reason:  serviceMonitorReasonCreated,
		message: "Perses dashboard is configured",
	}
}

func applyFailedDashboardResult(err error) integrationResult {
	return integrationResult{
		reason:  serviceMonitorReasonFailed,
		message: fmt.Sprintf("failed to reconcile Perses dashboards: %v", err),
	}
}

// prunePersesDashboards deletes dashboards owned by this Jumpstarter CR that
// are not desired. A nil desired set prunes every owned dashboard.
func (r *JumpstarterReconciler) prunePersesDashboards(ctx context.Context, js *operatorv1alpha1.Jumpstarter, desired map[string]struct{}) error {
	list := &unstructured.UnstructuredList{}
	list.SetGroupVersionKind(schema.GroupVersionKind{
		Group: persesGroup, Version: persesVersion, Kind: persesDashboardKind + "List",
	})
	if err := r.List(ctx, list, client.InNamespace(js.Namespace)); err != nil {
		if apimeta.IsNoMatchError(err) || apierrors.IsNotFound(err) {
			// Already gone, or the API is absent: nothing left to prune.
			return nil
		}
		return fmt.Errorf("list PersesDashboards: %w", err)
	}

	for i := range list.Items {
		dashboard := &list.Items[i]
		if _, ok := desired[dashboard.GetName()]; ok {
			continue
		}
		if !metav1.IsControlledBy(dashboard, js) {
			continue
		}
		// Pin the delete to the object whose ownership was just checked; a
		// conflict means it was replaced and the next pass re-reads it.
		if err := r.Delete(ctx, dashboard, deletePreconditions(dashboard)); err != nil &&
			!apierrors.IsNotFound(err) && !apimeta.IsNoMatchError(err) {
			return fmt.Errorf("delete stale PersesDashboard %s: %w", dashboard.GetName(), err)
		}
		logf.FromContext(ctx).Info("Deleted stale PersesDashboard", "name", dashboard.GetName())
	}
	return nil
}
