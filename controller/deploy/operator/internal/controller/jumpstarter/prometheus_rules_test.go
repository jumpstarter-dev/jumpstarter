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
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"testing"

	operatorv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/deploy/operator/api/v1alpha1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/yaml"
)

var prometheusRuleGVK = schema.GroupVersionKind{
	Group: prometheusRuleGroup, Version: prometheusRuleVersion, Kind: prometheusRuleKind,
}

func TestPrometheusRulesEnabled(t *testing.T) {
	tests := []struct {
		name string
		js   *operatorv1alpha1.Jumpstarter
		want bool
	}{
		{"nil telemetry", testJumpstarter(), false},
		{"unset telemetry metrics", func() *operatorv1alpha1.Jumpstarter {
			js := testJumpstarter()
			js.Spec.Telemetry = &operatorv1alpha1.TelemetryConfig{}
			return js
		}(), false},
		{"explicit true", func() *operatorv1alpha1.Jumpstarter {
			js := testJumpstarter()
			js.Spec.Telemetry = &operatorv1alpha1.TelemetryConfig{}
			js.Spec.Telemetry.Metrics.PrometheusRules = new(true)
			return js
		}(), true},
		{"explicit false", func() *operatorv1alpha1.Jumpstarter {
			js := testJumpstarter()
			js.Spec.Telemetry = &operatorv1alpha1.TelemetryConfig{}
			js.Spec.Telemetry.Metrics.PrometheusRules = new(false)
			return js
		}(), false},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			if got := prometheusRulesEnabled(tc.js); got != tc.want {
				t.Fatalf("prometheusRulesEnabled() = %v, want %v", got, tc.want)
			}
		})
	}
}

// groupingRE finds the label list of every aggregation in a rule expression.
var groupingRE = regexp.MustCompile(`(sum|max) by \(([^)]*)\)`)

func TestDesiredPrometheusRules(t *testing.T) {
	js := testJumpstarter()
	js.Spec.Telemetry = &operatorv1alpha1.TelemetryConfig{}
	js.Spec.Telemetry.Metrics.RuleLabels = map[string]string{
		"release":           "kube-prometheus-stack",
		prometheusRuleLabel: "false",
	}

	rules := desiredPrometheusRules(js)
	if got, want := rules.GetName(), "jumpstarter-starter-alerts"; got != want {
		t.Errorf("name = %q, want %q", got, want)
	}
	if got, want := rules.GetNamespace(), "lab"; got != want {
		t.Errorf("namespace = %q, want %q", got, want)
	}
	if rules.GroupVersionKind() != prometheusRuleGVK {
		t.Errorf("GVK = %v, want %v", rules.GroupVersionKind(), prometheusRuleGVK)
	}

	labels := rules.GetLabels()
	if labels[prometheusRuleLabel] != "true" {
		t.Errorf("%s = %q, want true (stable label must not be overridden)", prometheusRuleLabel, labels[prometheusRuleLabel])
	}
	if labels["release"] != "kube-prometheus-stack" {
		t.Errorf("release label = %q, want kube-prometheus-stack", labels["release"])
	}
	if labels["app.kubernetes.io/instance"] != js.Name {
		t.Errorf("instance label = %q, want %q", labels["app.kubernetes.io/instance"], js.Name)
	}

	spec, ok := rules.Object["spec"].(map[string]any)
	if !ok {
		t.Fatalf("spec is %T, want map[string]any", rules.Object["spec"])
	}
	groups, ok := spec["groups"].([]any)
	if !ok || len(groups) != 2 {
		t.Fatalf("groups = %#v, want 2 groups", spec["groups"])
	}

	alerts := 0
	for _, groupValue := range groups {
		group, ok := groupValue.(map[string]any)
		if !ok {
			t.Fatalf("group is %T, want map[string]any", groupValue)
		}
		ruleList, ok := group["rules"].([]any)
		if !ok || len(ruleList) == 0 {
			t.Fatalf("group %v has no rules", group["name"])
		}
		for _, ruleValue := range ruleList {
			rule, ok := ruleValue.(map[string]any)
			if !ok {
				t.Fatalf("rule is %T, want map[string]any", ruleValue)
			}
			if expr, ok := rule["expr"].(string); ok {
				for _, match := range groupingRE.FindAllStringSubmatch(expr, -1) {
					if !strings.Contains(match[2], "namespace") {
						t.Errorf("rule %v groups by %q without the deployment namespace:\n%s",
							rule["alert"], match[2], expr)
					}
				}
			}
			for _, key := range []string{"alert", "expr", "for", "labels", "annotations"} {
				if rule[key] == nil {
					t.Errorf("rule %v is missing %q", rule["alert"], key)
				}
			}
			annotations, ok := rule["annotations"].(map[string]any)
			if !ok || annotations["runbook_url"] == nil {
				t.Errorf("rule %v is missing a runbook_url annotation", rule["alert"])
			}
			alerts++
		}
	}
	if alerts != 7 {
		t.Errorf("alerts = %d, want 7", alerts)
	}

	assertAlertRule(t, rules, "JumpstarterOperationErrors", "warning", "15m",
		"increase(jumpstarter_operation_errors_total[5m])")
	assertAlertRule(t, rules, "JumpstarterOperationErrors", "warning", "15m",
		"by (namespace, exporter, error_type)")
	assertAlertRule(t, rules, "JumpstarterExporterIdle", "warning", "30m",
		"increase(jumpstarter_operations_total[1h])")
	// A single drop burst leaves the window before a pending period could
	// elapse, so this alert must have no hold.
	assertAlertRule(t, rules, "JumpstarterTelemetryDropped", "critical", "0s",
		"increase(jumpstarter_telemetry_dropped_total[5m])")
	// Every ratio must group numerator and denominator identically, and by the
	// deployment identity as well: two deployments sharing a Prometheus and an
	// exporter name must not merge into one ratio.
	assertAlertRule(t, rules, "JumpstarterOperationFailureRate", "warning", "15m",
		"by (namespace, exporter, operation)")
	assertAlertRule(t, rules, "JumpstarterLeaseAcquisitionFailureRate", "warning", "15m",
		"sum by (namespace) (rate(jumpstarter_lease_acquisitions_total[15m]))")
	assertAlertRule(t, rules, "JumpstarterOperationDurationHigh", "warning", "15m",
		"by (namespace, operation, le)")
	assertAlertRule(t, rules, "JumpstarterScrapeTimeouts", "critical", "15m",
		"by (namespace, exporter)")
	assertAlertRule(t, rules, "JumpstarterExporterIdle", "warning", "30m",
		"max by (namespace, exporter) (jumpstarter_active_sessions)")
}

// assertAlertRule finds an alert by name and asserts its severity, duration, and
// expression fragment.
func assertAlertRule(t *testing.T, rules *unstructured.Unstructured, name, severity, forDuration, exprFragment string) {
	t.Helper()

	spec, ok := rules.Object["spec"].(map[string]any)
	if !ok {
		t.Fatalf("spec is %T, want map[string]any", rules.Object["spec"])
	}
	groups, ok := spec["groups"].([]any)
	if !ok {
		t.Fatalf("groups is %T, want []any", spec["groups"])
	}
	for _, groupValue := range groups {
		group, ok := groupValue.(map[string]any)
		if !ok {
			continue
		}
		ruleList, ok := group["rules"].([]any)
		if !ok {
			continue
		}
		for _, ruleValue := range ruleList {
			rule, ok := ruleValue.(map[string]any)
			if !ok || rule["alert"] != name {
				continue
			}
			if rule["for"] != forDuration {
				t.Errorf("%s for = %v, want %s", name, rule["for"], forDuration)
			}
			labels, ok := rule["labels"].(map[string]any)
			if !ok || labels["severity"] != severity {
				t.Errorf("%s severity = %v, want %s", name, labels["severity"], severity)
			}
			expr, ok := rule["expr"].(string)
			if !ok || !strings.Contains(expr, exprFragment) {
				t.Errorf("%s expression = %q, want fragment %q", name, expr, exprFragment)
			}
			return
		}
	}
	t.Fatalf("alert %q not found", name)
}

// writePrometheusRules renders the generated PrometheusRule spec to a file and
// returns its path, ready for promtool.
func writePrometheusRules(t *testing.T, js *operatorv1alpha1.Jumpstarter) string {
	t.Helper()
	rules := desiredPrometheusRules(js)
	spec, ok := rules.Object["spec"].(map[string]any)
	if !ok {
		t.Fatalf("spec is %T, want map[string]any", rules.Object["spec"])
	}
	raw, err := yaml.Marshal(spec)
	if err != nil {
		t.Fatalf("marshal rules: %v", err)
	}
	path := filepath.Join(t.TempDir(), "rules.yaml")
	if err := os.WriteFile(path, raw, 0o600); err != nil {
		t.Fatalf("write rules: %v", err)
	}
	return path
}

func TestPrometheusRulesValidate(t *testing.T) {
	promtool, err := exec.LookPath("promtool")
	if err != nil {
		t.Skip("promtool is not installed")
	}

	js := testJumpstarter()
	js.Spec.Telemetry = &operatorv1alpha1.TelemetryConfig{}
	path := writePrometheusRules(t, js)

	out, err := exec.Command(promtool, "check", "rules", path).CombinedOutput()
	if err != nil {
		t.Fatalf("promtool check rules failed: %v\n%s", err, out)
	}
}

// deploymentIsolationTest feeds both failure-rate ratios two deployments that
// share an exporter name, with the healthy deployment carrying twenty times the
// traffic. Only the failing deployment may alert: an ungrouped ratio would be
// diluted below the threshold and would not carry the namespace label.
const deploymentIsolationTest = `rule_files:
  - __RULES__
evaluation_interval: 1m
tests:
  - interval: 1m
    input_series:
      - series: 'jumpstarter_operations_total{namespace="jumpstarter-a",exporter="lab-01",operation="flash",result="failure"}'
        values: '0+1x30'
      - series: 'jumpstarter_operations_total{namespace="jumpstarter-b",exporter="lab-01",operation="flash",result="success"}'
        values: '0+20x30'
      - series: 'jumpstarter_lease_acquisitions_total{namespace="jumpstarter-a",result="failure"}'
        values: '0+1x30'
      - series: 'jumpstarter_lease_acquisitions_total{namespace="jumpstarter-b",result="success"}'
        values: '0+20x30'
    alert_rule_test:
      - eval_time: 20m
        alertname: JumpstarterOperationFailureRate
        exp_alerts:
          - exp_labels:
              namespace: jumpstarter-a
              exporter: lab-01
              operation: flash
              severity: warning
            exp_annotations:
              summary: Jumpstarter operation failure rate is above 20%
              description: Exporter lab-01 reports more than 20% failed flash operations over 15 minutes.
              runbook_url: https://jumpstarter.dev/docs/getting-started/configuration/observability
      - eval_time: 20m
        alertname: JumpstarterLeaseAcquisitionFailureRate
        exp_alerts:
          - exp_labels:
              namespace: jumpstarter-a
              severity: warning
            exp_annotations:
              summary: Jumpstarter lease acquisition failure rate is above 10%
              description: More than 10% of lease acquisition attempts failed over 15 minutes.
              runbook_url: https://jumpstarter.dev/docs/getting-started/configuration/observability
`

// TestPrometheusRulesIsolateDeployments evaluates the ratios the way Prometheus
// does, so a grouping regression cannot pass on expression text alone.
func TestPrometheusRulesIsolateDeployments(t *testing.T) {
	promtool, err := exec.LookPath("promtool")
	if err != nil {
		t.Skip("promtool is not installed")
	}

	js := testJumpstarter()
	js.Spec.Telemetry = &operatorv1alpha1.TelemetryConfig{}
	rules := writePrometheusRules(t, js)

	testPath := filepath.Join(filepath.Dir(rules), "deployment-isolation.yaml")
	if err := os.WriteFile(testPath, []byte(strings.Replace(deploymentIsolationTest, "__RULES__", rules, 1)), 0o600); err != nil {
		t.Fatalf("write promtool test: %v", err)
	}
	out, err := exec.Command(promtool, "test", "rules", testPath).CombinedOutput()
	if err != nil {
		t.Fatalf("promtool test rules failed: %v\n%s", err, out)
	}
}

// A failed prune while the rules are disabled must not be reported as a clean
// Disabled condition: owned rules may still be evaluated.
func TestReconcilePrometheusRulesReportsPruneFailureWhenDisabled(t *testing.T) {
	s := runtime.NewScheme()
	if err := operatorv1alpha1.AddToScheme(s); err != nil {
		t.Fatalf("add operator scheme: %v", err)
	}

	js := testJumpstarter()
	js.Spec.Telemetry = &operatorv1alpha1.TelemetryConfig{}
	js.Spec.Telemetry.Metrics.PrometheusRules = new(false)

	owned := &unstructured.Unstructured{}
	owned.SetGroupVersionKind(prometheusRuleGVK)
	owned.SetName("jumpstarter-starter-alerts")
	owned.SetNamespace(js.Namespace)
	owned.SetOwnerReferences([]metav1.OwnerReference{
		*metav1.NewControllerRef(js, operatorv1alpha1.GroupVersion.WithKind("Jumpstarter")),
	})

	base := fake.NewClientBuilder().WithScheme(s).WithObjects(owned).Build()
	r := &JumpstarterReconciler{Client: &deleteConflictClient{Client: base}, Scheme: s}

	result, err := r.reconcilePrometheusRules(context.Background(), js)
	if err == nil {
		t.Fatal("reconcilePrometheusRules should report the prune failure for retry")
	}
	if result.reason != serviceMonitorReasonFailed {
		t.Fatalf("reason = %q, want %s", result.reason, serviceMonitorReasonFailed)
	}
	if !strings.Contains(result.message, "PrometheusRules") || !strings.Contains(result.message, "disabled") {
		t.Fatalf("message %q must name the cleanup failure and the disabled context", result.message)
	}
}
