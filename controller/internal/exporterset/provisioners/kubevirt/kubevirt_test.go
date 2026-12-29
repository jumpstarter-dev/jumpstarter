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

package kubevirt

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"strings"
	"testing"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	virtualtargetv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/virtualtarget/v1alpha1"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/exporterset"
	corev1 "k8s.io/api/core/v1"
	apiextensionsv1 "k8s.io/apiextensions-apiserver/pkg/apis/apiextensions/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	kubevirtv1 "kubevirt.io/api/core/v1"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
)

var testExporter = &jumpstarterdevv1alpha1.Exporter{
	ObjectMeta: metav1.ObjectMeta{
		Name:      "test-vm",
		Namespace: "test-ns",
	},
}

func TestParseParams_defaults(t *testing.T) {
	params := map[string]any{
		"namespace": "test-ns",
		"image":     "quay.io/test/image:latest",
	}

	p, err := parseParams(params)
	if err != nil {
		t.Fatal(err)
	}

	if p.Namespace != "test-ns" {
		t.Errorf("namespace = %q, want test-ns", p.Namespace)
	}
	if p.CPU != defaultCPU {
		t.Errorf("cpu = %d, want %d", p.CPU, defaultCPU)
	}
	if p.Memory != defaultMemory {
		t.Errorf("memory = %q, want %q", p.Memory, defaultMemory)
	}
	if got := p.Storage.Disks["root"].Size; got != defaultDiskSize {
		t.Errorf("root disk size = %q, want %q", got, defaultDiskSize)
	}
	if p.Image != "quay.io/test/image:latest" {
		t.Errorf("image = %q", p.Image)
	}
}

func TestParseParams_requiresNamespace(t *testing.T) {
	params := map[string]any{
		"image": "quay.io/test/image:latest",
	}

	_, err := parseParams(params)
	if err == nil {
		t.Fatal("expected error for missing namespace")
	}
}

func TestParseParams_requiresImage(t *testing.T) {
	params := map[string]any{
		"namespace": "test-ns",
	}

	_, err := parseParams(params)
	if err == nil {
		t.Fatal("expected error for missing image")
	}
}

func TestParseParams_overridesResources(t *testing.T) {
	params := map[string]any{
		"namespace": "test-ns",
		"image":     "quay.io/test/image:latest",
		"resources": map[string]any{
			"cpu":     8,
			"memory":  "16Gi",
			"storage": "100Gi",
		},
	}

	p, err := parseParams(params)
	if err != nil {
		t.Fatal(err)
	}

	if p.CPU != 8 {
		t.Errorf("cpu = %d, want 8", p.CPU)
	}
	if p.Memory != "16Gi" {
		t.Errorf("memory = %q, want 16Gi", p.Memory)
	}
	if got := p.Storage.Disks["root"].Size; got != "100Gi" {
		t.Errorf("root disk size = %q, want 100Gi", got)
	}
}

func TestParseParams_validatesSSHAccess(t *testing.T) {
	base := map[string]any{
		"namespace": "test-ns",
		"image":     "quay.io/test/image:latest",
	}

	for _, valid := range []string{"", "NodePort", "LoadBalancer"} {
		params := maps.Clone(base)
		params["sshAccess"] = valid
		if _, err := parseParams(params); err != nil {
			t.Errorf("sshAccess=%q should be valid: %v", valid, err)
		}
	}

	params := maps.Clone(base)
	params["sshAccess"] = "Invalid"
	if _, err := parseParams(params); err == nil {
		t.Error("sshAccess=Invalid should fail")
	}
}

func TestParseParams_rejectsInvalidMemory(t *testing.T) {
	params := map[string]any{
		"namespace": "test-ns",
		"image":     "quay.io/test/image:latest",
		"resources": map[string]any{
			"memory": "not-a-quantity",
		},
	}

	_, err := parseParams(params)
	if err == nil {
		t.Fatal("expected error for invalid memory")
	}
}

func TestParseParams_rejectsDiskNamesLongerThanTheVirtioBlkID(t *testing.T) {
	params := map[string]any{
		"namespace": "test-ns",
		"image":     "quay.io/test/image:latest",
		"storage": map[string]any{
			"type": "dataVolume",
			"disks": map[string]any{
				"root":                  map[string]any{"size": "10Gi"},
				"abcdefghijklmnopqrstu": map[string]any{"size": "1Gi"},
			},
		},
	}

	_, err := parseParams(params)
	if err == nil {
		t.Fatal("expected error for a disk name longer than the virtio-blk ID")
	}
}

func TestEnrichExporterExport_injectsPowerAndConsoleForContainerDisk(t *testing.T) {
	prov := New("dev", nil)

	params := map[string]any{
		"namespace": "test-ns",
		"image":     "quay.io/test/image:latest",
		"sshAccess": "NodePort",
	}

	result, err := prov.EnrichExporterExport(context.Background(), nil, nil, params, testExporter)
	if err != nil {
		t.Fatal(err)
	}

	assertDriverExists(t, result, "power", kubevirtPowerType)
	assertDriverExists(t, result, "console", kubevirtConsoleType)
	// Flashing requires DataVolume-backed disks, so a containerDisk VM gets no
	// storage driver at all.
	if d := findDriver(result, "storage"); d != nil {
		t.Errorf("storage driver injected for containerDisk storage")
	}
}

func TestEnrichExporterExport_forwardPortsNotInjectedWithoutVTC(t *testing.T) {
	prov := New("dev", nil)

	params := map[string]any{
		"namespace": "test-ns",
		"image":     "quay.io/test/image:latest",
		"forwardPorts": map[string]any{
			"adb":  6520,
			"http": 8080,
		},
	}

	result, err := prov.EnrichExporterExport(context.Background(), nil, nil, params, testExporter)
	if err != nil {
		t.Fatal(err)
	}

	if findDriver(result, "adb") != nil {
		t.Error("adb driver should not be injected without a resolvable VTC")
	}
	if findDriver(result, "http") != nil {
		t.Error("http driver should not be injected without a resolvable VTC")
	}
}

func TestEnrichExporterExport_skipsForwardPortWithExistingDriver(t *testing.T) {
	prov := New("dev", nil)

	existing := []virtualtargetv1alpha1.DriverConfig{
		{Name: "adb", Type: "jumpstarter_driver_adb.driver.AdbServer"},
	}

	params := map[string]any{
		"namespace": "test-ns",
		"image":     "quay.io/test/image:latest",
		"forwardPorts": map[string]any{
			"adb": 6520,
		},
	}

	result, err := prov.EnrichExporterExport(context.Background(), nil, existing, params, testExporter)
	if err != nil {
		t.Fatal(err)
	}

	adbDrivers := 0
	for _, d := range result {
		if d.Name == "adb" {
			adbDrivers++
		}
	}
	if adbDrivers != 1 {
		t.Errorf("expected exactly 1 adb driver, got %d", adbDrivers)
	}

	adb := findDriver(result, "adb")
	if adb.Type != "jumpstarter_driver_adb.driver.AdbServer" {
		t.Errorf("adb driver type = %q, want user-declared type", adb.Type)
	}
}

func TestEnrichExporterExport_preservesExistingDrivers(t *testing.T) {
	prov := New("dev", nil)

	existing := []virtualtargetv1alpha1.DriverConfig{
		{Name: "custom", Type: "my.custom.Driver"},
	}

	params := map[string]any{
		"namespace": "test-ns",
		"image":     "quay.io/test/image:latest",
	}

	result, err := prov.EnrichExporterExport(context.Background(), nil, existing, params, testExporter)
	if err != nil {
		t.Fatal(err)
	}

	if findDriver(result, "custom") == nil {
		t.Error("existing custom driver was lost")
	}
}

func TestEnrichExporterExport_doesNotDuplicateKubevirt(t *testing.T) {
	prov := New("dev", nil)

	existing := []virtualtargetv1alpha1.DriverConfig{
		{Name: "kubevirt", Type: kubevirtDriverType},
	}

	params := map[string]any{
		"namespace": "test-ns",
		"image":     "quay.io/test/image:latest",
	}

	result, err := prov.EnrichExporterExport(context.Background(), nil, existing, params, testExporter)
	if err != nil {
		t.Fatal(err)
	}

	if len(result) != 1 {
		t.Errorf("expected 1 driver (user-provided kubevirt only), got %d", len(result))
	}
}

func TestEnrichExporterExport_namespaceInConfig(t *testing.T) {
	prov := New("dev", nil)

	params := map[string]any{
		"namespace": "remote-ns",
		"image":     "quay.io/test/image:latest",
	}

	result, err := prov.EnrichExporterExport(context.Background(), nil, nil, params, testExporter)
	if err != nil {
		t.Fatal(err)
	}

	powerDriver := findDriver(result, "power")
	if powerDriver == nil {
		t.Fatal("power driver not found")
	}

	config := unmarshalConfig(t, powerDriver.Config)
	if got := config["namespace"]; got != "remote-ns" {
		t.Errorf("power namespace = %v, want remote-ns", got)
	}
	if got := config["vm_name"]; got != "test-vm" {
		t.Errorf("power vm_name = %v, want test-vm", got)
	}
}

func TestEnrichExporterExport_storageConfigUsesProvisionedDiskSettings(t *testing.T) {
	prov := New("dev", nil)
	params := map[string]any{
		"namespace": "remote-ns",
		"image":     "quay.io/test/image:latest",
		"storage": map[string]any{
			"type":        "dataVolume",
			"size":        "40Gi",
			"accessModes": []any{"ReadWriteMany"},
			"source": map[string]any{
				"http": map[string]any{"url": "https://example.com/disk.qcow2"},
			},
		},
	}

	result, err := prov.EnrichExporterExport(context.Background(), nil, nil, params, testExporter)
	if err != nil {
		t.Fatal(err)
	}

	storageDriver := findDriver(result, "storage")
	if storageDriver == nil {
		t.Fatal("storage driver not found")
	}
	config := unmarshalConfig(t, storageDriver.Config)
	root := config["disks"].(map[string]any)["root"].(map[string]any)
	if got := root["size"]; got != "40Gi" {
		t.Errorf("storage disk_size = %v, want 40Gi", got)
	}
	accessModes, ok := root["access_modes"].([]any)
	if !ok || len(accessModes) != 1 || accessModes[0] != "ReadWriteMany" {
		t.Errorf("storage access_modes = %#v, want [ReadWriteMany]", root["access_modes"])
	}
}

func TestResolveServiceAddress_nodePortUsesNodeAddress(t *testing.T) {
	service := &corev1.Service{
		ObjectMeta: metav1.ObjectMeta{Name: "test-vm-ssh", Namespace: "remote-ns"},
		Spec: corev1.ServiceSpec{
			Type:      corev1.ServiceTypeNodePort,
			ClusterIP: "10.96.0.42",
			Ports: []corev1.ServicePort{{
				Port:     22,
				NodePort: 30222,
			}},
		},
	}
	node := &corev1.Node{
		ObjectMeta: metav1.ObjectMeta{Name: "worker-1"},
		Status: corev1.NodeStatus{Addresses: []corev1.NodeAddress{
			{Type: corev1.NodeInternalIP, Address: "192.0.2.20"},
			{Type: corev1.NodeExternalIP, Address: "198.51.100.20"},
		}},
	}
	prov, vtc := newRemoteTestProvisioner(t, service, node)

	host, port, err := prov.resolveServiceAddress(
		context.Background(), vtc, &KubevirtParams{Namespace: "remote-ns"}, "test-vm-ssh", 22000,
	)
	if err != nil {
		t.Fatal(err)
	}
	if host != "198.51.100.20" || port != 30222 {
		t.Errorf("address = %s:%d, want 198.51.100.20:30222", host, port)
	}
}

func TestResolveServiceAddress_pendingLoadBalancerReturnsError(t *testing.T) {
	service := &corev1.Service{
		ObjectMeta: metav1.ObjectMeta{Name: "test-vm-ssh", Namespace: "remote-ns"},
		Spec: corev1.ServiceSpec{
			Type:      corev1.ServiceTypeLoadBalancer,
			ClusterIP: "10.96.0.42",
			Ports:     []corev1.ServicePort{{Port: 22}},
		},
	}
	prov, vtc := newRemoteTestProvisioner(t, service)

	if _, _, err := prov.resolveServiceAddress(
		context.Background(), vtc, &KubevirtParams{Namespace: "remote-ns"}, "test-vm-ssh", 22000,
	); err == nil {
		t.Fatal("expected error while LoadBalancer has no ingress address")
	}
}

// Under ExitAndReplace the exporter's exit has to complete the Pod, so no other
// container may outlive it and nothing may restart it.
func TestRenderPod_recycleStrategyDecidesRestart(t *testing.T) {
	for strategy, want := range map[virtualtargetv1alpha1.RecycleStrategy]corev1.RestartPolicy{
		virtualtargetv1alpha1.RecycleStrategyExitAndReplace: corev1.RestartPolicyNever,
		virtualtargetv1alpha1.RecycleStrategyInPlaceReuse:   corev1.RestartPolicyAlways,
	} {
		t.Run(string(strategy), func(t *testing.T) {
			prov, vtc, _ := newRemoteTestProvisionerWithRemote(t)
			exporterSet := &virtualtargetv1alpha1.ExporterSet{
				ObjectMeta: metav1.ObjectMeta{Name: "test-set", Namespace: "test-ns"},
				Spec:       virtualtargetv1alpha1.ExporterSetSpec{RecycleStrategy: strategy},
			}
			params := map[string]any{"namespace": "vm-ns", "image": "quay.io/test/image:latest"}

			pod, err := prov.RenderPod(context.Background(), exporterSet, vtc, params, nil, testExporter.DeepCopy())
			if err != nil {
				t.Fatal(err)
			}
			if pod.Spec.RestartPolicy != want {
				t.Errorf("restartPolicy = %q, want %q", pod.Spec.RestartPolicy, want)
			}
			if len(pod.Spec.InitContainers) != 0 || len(pod.Spec.Containers) != 1 {
				t.Fatalf("the exporter must be the only container, got init %v, main %v",
					pod.Spec.InitContainers, pod.Spec.Containers)
			}
			if exporter := pod.Spec.Containers[0]; exporter.Name != "exporter" || exporter.RestartPolicy != nil {
				t.Errorf("container %q with restartPolicy %v, want exporter following the Pod's policy",
					exporter.Name, exporter.RestartPolicy)
			}
		})
	}
}

// Cleanup deletes only the VM and leaves its Services to garbage collection.
func TestRenderPod_servicesAreOwnedByTheVM(t *testing.T) {
	vm := &kubevirtv1.VirtualMachine{ObjectMeta: metav1.ObjectMeta{
		Name: testExporter.Name, Namespace: "vm-ns", UID: "vm-uid",
		Labels: map[string]string{
			labelManagedBy: "jumpstarter", labelProvenance: ProvisionerName, labelExporter: testExporter.Name,
		},
	}}
	prov, vtc, remote := newRemoteTestProvisionerWithRemote(t, vm)
	params := map[string]any{
		"namespace": "vm-ns", "image": "quay.io/test/image:latest",
		"sshAccess": "NodePort", "forwardPorts": map[string]any{"web": 8080},
	}
	ctx := context.Background()
	if _, err := prov.RenderPod(ctx, &virtualtargetv1alpha1.ExporterSet{}, vtc, params, nil, testExporter.DeepCopy()); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"test-vm-ssh", "test-vm-web"} {
		var svc corev1.Service
		if err := remote.Get(ctx, client.ObjectKey{Namespace: "vm-ns", Name: name}, &svc); err != nil {
			t.Fatal(err)
		}
		if len(svc.OwnerReferences) != 1 || svc.OwnerReferences[0].UID != vm.UID {
			t.Errorf("Service %s owners = %v, want VM %s", name, svc.OwnerReferences, vm.UID)
		}
	}
}

func TestRenderPod_rejectedNamespaceCanBeCorrected(t *testing.T) {
	ctx := context.Background()
	foreign := &kubevirtv1.VirtualMachine{ObjectMeta: metav1.ObjectMeta{Name: testExporter.Name, Namespace: "wrong-ns"}}
	prov, vtc, remote := newRemoteTestProvisionerWithRemote(t, foreign)
	exporterSet := &virtualtargetv1alpha1.ExporterSet{}
	exporter := testExporter.DeepCopy()
	params := map[string]any{"namespace": "wrong-ns", "image": "quay.io/test/image:latest"}
	if _, err := prov.RenderPod(ctx, exporterSet, vtc, params, nil, exporter); err == nil {
		t.Fatal("RenderPod() took over a VM it does not manage")
	}

	params["namespace"] = "right-ns"
	if _, err := prov.RenderPod(ctx, exporterSet, vtc, params, nil, exporter); err != nil {
		t.Fatalf("RenderPod() after the correction: %v", err)
	}
	key := client.ObjectKey{Name: testExporter.Name, Namespace: "right-ns"}
	if err := remote.Get(ctx, key, &kubevirtv1.VirtualMachine{}); err != nil {
		t.Error(err)
	}
}

func TestCleanup_withoutNamespaceParameter(t *testing.T) {
	ctx := context.Background()
	vm := &kubevirtv1.VirtualMachine{ObjectMeta: metav1.ObjectMeta{Name: testExporter.Name, Namespace: "vm-ns"}}
	prov, vtc, remote := newRemoteTestProvisionerWithRemote(t, vm)
	if err := prov.Client.Create(ctx, vtc); err != nil {
		t.Fatal(err)
	}
	exporterSet := &virtualtargetv1alpha1.ExporterSet{
		ObjectMeta: metav1.ObjectMeta{Name: "test-set", Namespace: vtc.Namespace},
		Spec:       virtualtargetv1alpha1.ExporterSetSpec{VirtualTargetClassName: vtc.Name},
	}
	exporter := testExporter.DeepCopy()
	exporter.Annotations = map[string]string{annotationNamespace: "vm-ns"}

	if err := prov.Cleanup(ctx, exporterSet, exporter); err != nil {
		t.Fatalf("Cleanup() error = %v", err)
	}
	if err := remote.Get(ctx, client.ObjectKeyFromObject(vm), vm); !apierrors.IsNotFound(err) {
		t.Errorf("VM still there after Cleanup: err = %v", err)
	}
}

func TestCleanup_followsReclaimPolicy(t *testing.T) {
	for policy, wantVM := range map[virtualtargetv1alpha1.ReclaimPolicy]bool{
		virtualtargetv1alpha1.ReclaimPolicyDelete: false,
		virtualtargetv1alpha1.ReclaimPolicyRetain: true,
	} {
		t.Run(string(policy), func(t *testing.T) {
			ctx := context.Background()
			vm := &kubevirtv1.VirtualMachine{ObjectMeta: metav1.ObjectMeta{Name: testExporter.Name, Namespace: "vm-ns"}}
			prov, vtc, remote := newRemoteTestProvisionerWithRemote(t, vm)
			vtc.Spec.ReclaimPolicy = policy
			vtc.Spec.Parameters = &apiextensionsv1.JSON{Raw: []byte(`{"namespace":"vm-ns","storage":{"type":"dataVolume"}}`)}
			if err := prov.Client.Create(ctx, vtc); err != nil {
				t.Fatal(err)
			}
			exporterSet := &virtualtargetv1alpha1.ExporterSet{
				ObjectMeta: metav1.ObjectMeta{Name: "test-set", Namespace: vtc.Namespace},
				Spec: virtualtargetv1alpha1.ExporterSetSpec{
					VirtualTargetClassName: vtc.Name,
					// Overrides one key inside a class-level map.
					Parameters: &apiextensionsv1.JSON{Raw: []byte(`{"storage":{"size":"40Gi"}}`)},
				},
			}

			for range 2 { // the reconciler repeats Cleanup until the Exporter is deleted
				if err := prov.Cleanup(ctx, exporterSet, testExporter); err != nil {
					t.Fatalf("Cleanup() error = %v", err)
				}
			}

			err := remote.Get(ctx, client.ObjectKeyFromObject(vm), vm)
			if client.IgnoreNotFound(err) != nil {
				t.Fatal(err)
			}
			if hasVM := err == nil; hasVM != wantVM {
				t.Errorf("VM exists = %v, want %v", hasVM, wantVM)
			}
		})
	}
}

// Deleting the class first must neither block the set's deletion nor lose the
// class's latest reclaim policy.
func TestReconcile_classDeletedBeforeSet(t *testing.T) {
	for policy, wantVM := range map[virtualtargetv1alpha1.ReclaimPolicy]bool{
		virtualtargetv1alpha1.ReclaimPolicyDelete: false,
		virtualtargetv1alpha1.ReclaimPolicyRetain: true,
	} {
		t.Run(string(policy), func(t *testing.T) {
			ctx := context.Background()
			vm := &kubevirtv1.VirtualMachine{ObjectMeta: metav1.ObjectMeta{Name: testExporter.Name, Namespace: "vm-ns"}}
			prov, vtc, remote := newRemoteTestProvisionerWithRemote(t, vm)
			c := prov.Client
			vtc.Spec.Parameters = &apiextensionsv1.JSON{Raw: []byte(`{"namespace":"vm-ns","cloudInit":"password: hunter2"}`)}
			exporterSet, _, reconcile := createOwningSet(t, prov, vtc)
			setKey := client.ObjectKeyFromObject(exporterSet)
			must := func(err error) {
				t.Helper()
				if err != nil {
					t.Fatal(err)
				}
			}

			reconcile()
			vtc.Spec.ReclaimPolicy = policy
			must(c.Update(ctx, vtc))
			reconcile()
			must(c.Get(ctx, setKey, exporterSet))
			if strings.Contains(fmt.Sprint(exporterSet.Annotations), "hunter2") {
				t.Errorf("cloud-init copied to the ExporterSet: %v", exporterSet.Annotations)
			}

			must(c.Delete(ctx, vtc))
			must(c.Delete(ctx, exporterSet))
			reconcile()

			if err := c.Get(ctx, setKey, exporterSet); !apierrors.IsNotFound(err) {
				t.Errorf("ExporterSet not deleted: err = %v", err)
			}
			err := remote.Get(ctx, client.ObjectKeyFromObject(vm), vm)
			must(client.IgnoreNotFound(err))
			if hasVM := err == nil; hasVM != wantVM {
				t.Errorf("VM exists = %v, want %v", hasVM, wantVM)
			}
		})
	}
}

// Parameters that cannot produce a VM must stop the set before it creates
// Exporters, but not keep finished ones or block the set's deletion.
func TestReconcile_invalidParameters(t *testing.T) {
	ctx := context.Background()
	vm := &kubevirtv1.VirtualMachine{ObjectMeta: metav1.ObjectMeta{Name: testExporter.Name, Namespace: "vm-ns"}}
	prov, vtc, remote := newRemoteTestProvisionerWithRemote(t, vm)
	c := prov.Client
	valid := &apiextensionsv1.JSON{Raw: []byte(`{"namespace":"vm-ns","image":"quay.io/test/image:latest"}`)}
	noNamespace := &apiextensionsv1.JSON{Raw: []byte(`{"image":"quay.io/test/image:latest"}`)}
	must := func(err error) {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
	}
	exporterCount := func() int {
		t.Helper()
		exporters := &jumpstarterdevv1alpha1.ExporterList{}
		must(c.List(ctx, exporters))
		return len(exporters.Items)
	}

	vtc.Spec.Parameters = noNamespace
	exporterSet, finished, reconcile := createOwningSet(t, prov, vtc)
	finished.Spec.Enabled = new(false)
	finished.Annotations = map[string]string{annotationNamespace: "vm-ns"}
	must(c.Update(ctx, finished))
	for range 3 {
		reconcile()
	}

	if err := remote.Get(ctx, client.ObjectKeyFromObject(vm), vm); !apierrors.IsNotFound(err) {
		t.Errorf("VM of the finished exporter still there: err = %v", err)
	}
	if n := exporterCount(); n != 0 {
		t.Errorf("%d Exporters with invalid parameters, want 0", n)
	}
	setKey := client.ObjectKeyFromObject(exporterSet)
	must(c.Get(ctx, setKey, exporterSet))
	available := meta.FindStatusCondition(exporterSet.Status.Conditions,
		string(virtualtargetv1alpha1.ExporterSetConditionAvailable))
	if available == nil || available.Status != metav1.ConditionFalse ||
		available.Reason != "InvalidParameters" || !strings.Contains(available.Message, `"namespace"`) {
		t.Errorf("Available condition = %+v, want False/InvalidParameters naming the namespace", available)
	}

	vtc.Spec.Parameters = valid
	must(c.Update(ctx, vtc))
	reconcile()
	if n := exporterCount(); n != 1 {
		t.Fatalf("%d Exporters after the parameters were fixed, want 1", n)
	}

	// The new Exporter has no VM yet.
	vtc.Spec.Parameters = noNamespace
	must(c.Update(ctx, vtc))
	must(c.Delete(ctx, exporterSet))
	reconcile()
	if err := c.Get(ctx, setKey, exporterSet); !apierrors.IsNotFound(err) {
		t.Errorf("ExporterSet not deleted: err = %v", err)
	}
}

// A live set retries until the Secret is back, but a deleted one must not hang on it.
func TestCleanup_missingCredentialsSecret(t *testing.T) {
	ctx := context.Background()
	prov, vtc, _ := newRemoteTestProvisionerWithRemote(t)
	vtc.Spec.Parameters = &apiextensionsv1.JSON{Raw: []byte(`{"namespace":"vm-ns"}`)}
	if err := prov.Client.Create(ctx, vtc); err != nil {
		t.Fatal(err)
	}
	secret := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "credentials", Namespace: "test-ns"}}
	if err := prov.Client.Delete(ctx, secret); err != nil {
		t.Fatal(err)
	}
	exporterSet := &virtualtargetv1alpha1.ExporterSet{
		ObjectMeta: metav1.ObjectMeta{Name: "test-set", Namespace: vtc.Namespace},
		Spec:       virtualtargetv1alpha1.ExporterSetSpec{VirtualTargetClassName: vtc.Name},
	}

	err := prov.Cleanup(ctx, exporterSet, testExporter)
	if _, orphaned := errors.AsType[*exporterset.OrphanedResourcesError](err); orphaned || !apierrors.IsNotFound(err) {
		t.Errorf("Cleanup() for a live set = %v, want the NotFound error", err)
	}

	now := metav1.Now()
	exporterSet.DeletionTimestamp = &now
	err = prov.Cleanup(ctx, exporterSet, testExporter)
	orphaned, ok := errors.AsType[*exporterset.OrphanedResourcesError](err)
	if !ok {
		t.Fatalf("Cleanup() for a deleted set = %v, want OrphanedResourcesError", err)
	}
	if !strings.Contains(orphaned.Message, "vm-ns/"+testExporter.Name) {
		t.Errorf("message does not name the VM: %q", orphaned.Message)
	}
}

func TestNamespaceChange_keepsTheExistingVM(t *testing.T) {
	ctx := context.Background()
	prov, vtc, remote := newRemoteTestProvisionerWithRemote(t)
	exporterSet := &virtualtargetv1alpha1.ExporterSet{
		ObjectMeta: metav1.ObjectMeta{Name: "test-set", Namespace: vtc.Namespace},
		Spec:       virtualtargetv1alpha1.ExporterSetSpec{VirtualTargetClassName: vtc.Name},
	}
	params := map[string]any{"namespace": "old-ns", "image": "quay.io/test/image:latest"}
	exporter := testExporter.DeepCopy()
	if _, err := prov.RenderPod(ctx, exporterSet, vtc, params, nil, exporter); err != nil {
		t.Fatal(err)
	}
	// Drop the record, as if the controller died before writing it, and retry.
	exporter.Annotations = nil
	if err := prov.Client.Update(ctx, exporter); err != nil {
		t.Fatal(err)
	}
	if _, err := prov.RenderPod(ctx, exporterSet, vtc, params, nil, exporter); err != nil {
		t.Fatal(err)
	}

	params["namespace"] = "new-ns"
	vtc.Spec.Parameters = &apiextensionsv1.JSON{Raw: []byte(`{"namespace":"new-ns"}`)}
	if err := prov.Client.Create(ctx, vtc); err != nil {
		t.Fatal(err)
	}
	exporter = &jumpstarterdevv1alpha1.Exporter{}
	if err := prov.Client.Get(ctx, client.ObjectKeyFromObject(testExporter), exporter); err != nil {
		t.Fatal(err)
	}

	drivers, err := prov.EnrichExporterExport(ctx, vtc, nil, params, exporter)
	if err != nil {
		t.Fatal(err)
	}
	if got := unmarshalConfig(t, findDriver(drivers, "power").Config)["namespace"]; got != "old-ns" {
		t.Errorf("power driver namespace = %v, want old-ns", got)
	}

	// A lost Pod is rendered again.
	if _, err := prov.RenderPod(ctx, exporterSet, vtc, params, nil, exporter); err != nil {
		t.Fatal(err)
	}
	vms := &kubevirtv1.VirtualMachineList{}
	if err := remote.List(ctx, vms); err != nil {
		t.Fatal(err)
	}
	if len(vms.Items) != 1 || vms.Items[0].Namespace != "old-ns" {
		t.Errorf("want one VM, in old-ns; got %d: %v", len(vms.Items), vms.Items)
	}

	if err := prov.Cleanup(ctx, exporterSet, exporter); err != nil {
		t.Fatal(err)
	}
	if err := remote.List(ctx, vms); err != nil {
		t.Fatal(err)
	}
	if len(vms.Items) != 0 {
		t.Errorf("%d VMs left after Cleanup", len(vms.Items))
	}
}

// --- helpers ---

// createOwningSet stores vtc and an ExporterSet that owns testExporter. It
// returns the set, the exporter and a function that reconciles the set.
func createOwningSet(
	t *testing.T,
	prov *Provisioner,
	vtc *virtualtargetv1alpha1.VirtualTargetClass,
) (*virtualtargetv1alpha1.ExporterSet, *jumpstarterdevv1alpha1.Exporter, func()) {
	t.Helper()
	ctx := context.Background()
	c := prov.Client
	labels := map[string]string{"app": "test-set"}
	exporterSet := &virtualtargetv1alpha1.ExporterSet{
		ObjectMeta: metav1.ObjectMeta{Name: "test-set", Namespace: vtc.Namespace, UID: "test-set-uid"},
		Spec: virtualtargetv1alpha1.ExporterSetSpec{
			VirtualTargetClassName: vtc.Name,
			Selector:               metav1.LabelSelector{MatchLabels: labels},
			MinReplicas:            1,
			MaxReplicas:            1,
		},
	}
	exporterSet.Spec.Template.Metadata.Labels = labels
	vtc.Spec.Provisioner = ProvisionerName
	for _, obj := range []client.Object{vtc, exporterSet} {
		if err := c.Create(ctx, obj); err != nil {
			t.Fatal(err)
		}
	}

	exporter := &jumpstarterdevv1alpha1.Exporter{}
	if err := c.Get(ctx, client.ObjectKeyFromObject(testExporter), exporter); err != nil {
		t.Fatal(err)
	}
	exporter.Labels = labels
	exporter.OwnerReferences = []metav1.OwnerReference{
		*metav1.NewControllerRef(exporterSet, virtualtargetv1alpha1.GroupVersion.WithKind("ExporterSet")),
	}
	if err := c.Update(ctx, exporter); err != nil {
		t.Fatal(err)
	}

	reconciler := &exporterset.ExporterSetReconciler{Client: c, Scheme: c.Scheme(), Provisioner: prov}
	return exporterSet, exporter, func() {
		t.Helper()
		if _, err := reconciler.Reconcile(ctx, ctrl.Request{NamespacedName: client.ObjectKeyFromObject(exporterSet)}); err != nil {
			t.Fatalf("Reconcile() error = %v", err)
		}
	}
}

func newRemoteTestProvisioner(
	t *testing.T,
	objects ...client.Object,
) (*Provisioner, *virtualtargetv1alpha1.VirtualTargetClass) {
	t.Helper()
	prov, vtc, _ := newRemoteTestProvisionerWithRemote(t, objects...)
	return prov, vtc
}

// newRemoteTestProvisionerWithRemote also returns the remote client, so a test can
// inspect what the provisioner wrote to the remote cluster.
func newRemoteTestProvisionerWithRemote(
	t *testing.T,
	objects ...client.Object,
) (*Provisioner, *virtualtargetv1alpha1.VirtualTargetClass, client.Client) {
	t.Helper()
	scheme := runtime.NewScheme()
	if err := corev1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	if err := virtualtargetv1alpha1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	if err := jumpstarterdevv1alpha1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	secret := &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{Name: "credentials", Namespace: "test-ns"},
	}
	managementClient := fake.NewClientBuilder().WithScheme(scheme).WithObjects(secret, testExporter.DeepCopy()).
		WithStatusSubresource(&virtualtargetv1alpha1.ExporterSet{}).Build()
	remoteClient := fake.NewClientBuilder().WithScheme(remoteScheme()).WithObjects(objects...).Build()
	vtc := &virtualtargetv1alpha1.VirtualTargetClass{
		ObjectMeta: metav1.ObjectMeta{Name: "kubevirt-class", Namespace: "test-ns"},
		Spec: virtualtargetv1alpha1.VirtualTargetClassSpec{
			CredentialsSecretRef: &corev1.LocalObjectReference{Name: "credentials"},
		},
	}

	var storedSecret corev1.Secret
	if err := managementClient.Get(context.Background(), types.NamespacedName{
		Name: "credentials", Namespace: "test-ns",
	}, &storedSecret); err != nil {
		t.Fatal(err)
	}
	prov := New("dev", managementClient)
	prov.remoteClients.set("test-ns/kubevirt-class/"+storedSecret.ResourceVersion, remoteClient)
	return prov, vtc, remoteClient
}

func findDriver(drivers []virtualtargetv1alpha1.DriverConfig, name string) *virtualtargetv1alpha1.DriverConfig {
	for i := range drivers {
		if drivers[i].Name == name {
			return &drivers[i]
		}
	}
	return nil
}

func assertDriverExists(t *testing.T, drivers []virtualtargetv1alpha1.DriverConfig, name, expectedType string) {
	t.Helper()
	d := findDriver(drivers, name)
	if d == nil {
		t.Errorf("driver %q not found", name)
		return
	}
	if d.Type != expectedType {
		t.Errorf("driver %q type = %q, want %q", name, d.Type, expectedType)
	}
}

func unmarshalConfig(t *testing.T, raw *apiextensionsv1.JSON) map[string]any {
	t.Helper()
	if raw == nil || raw.Raw == nil {
		t.Fatal("config is nil")
	}
	var config map[string]any
	if err := json.Unmarshal(raw.Raw, &config); err != nil {
		t.Fatalf("unmarshal config: %v", err)
	}
	return config
}
