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
	"maps"
	"os/exec"
	"strings"
	"testing"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	virtualtargetv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/virtualtarget/v1alpha1"
	corev1 "k8s.io/api/core/v1"
	apiextensionsv1 "k8s.io/apiextensions-apiserver/pkg/apis/apiextensions/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/clientcmd"
	clientcmdapi "k8s.io/client-go/tools/clientcmd/api"
	kubevirtv1 "kubevirt.io/api/core/v1"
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

func TestRenderPodBootConfiguration(t *testing.T) {
	for _, tc := range []struct {
		name             string
		parameters       map[string]any
		wantArchitecture string
		wantEFI          bool
		wantError        string
	}{
		{name: "omitted"},
		{name: "EFI disabled", parameters: map[string]any{"uefi": false}},
		{name: "EFI with cluster architecture", parameters: map[string]any{"uefi": true}, wantEFI: true},
		{
			name: "Arm64", parameters: map[string]any{"architecture": "arm64"},
			wantArchitecture: "arm64",
		},
		{
			name: "Arm64 with EFI", parameters: map[string]any{"architecture": "arm64", "uefi": true},
			wantArchitecture: "arm64", wantEFI: true,
		},
		{
			name: "AMD64 with EFI", parameters: map[string]any{"architecture": "amd64", "uefi": true},
			wantArchitecture: "amd64", wantEFI: true,
		},
		{
			name: "invalid EFI type", parameters: map[string]any{"uefi": "true"},
			wantError: "uefi must be a boolean",
		},
		{
			name: "unsupported architecture", parameters: map[string]any{"architecture": "aarch64"},
			wantError: "architecture must be one of",
		},
		{
			name: "invalid architecture type", parameters: map[string]any{"architecture": true},
			wantError: "architecture must be one of",
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			prov, vtc, remote := newRemoteTestProvisionerWithRemote(t)
			exporterSet := &virtualtargetv1alpha1.ExporterSet{
				ObjectMeta: metav1.ObjectMeta{Name: "test-set", Namespace: "test-ns"},
			}
			params := map[string]any{
				"namespace": "test-ns",
				"image":     "quay.io/test/image:latest",
			}
			maps.Copy(params, tc.parameters)
			ctx := context.Background()
			_, err := prov.RenderPod(ctx, exporterSet, vtc, params, nil, testExporter)
			if tc.wantError != "" {
				if err == nil || !strings.Contains(err.Error(), tc.wantError) {
					t.Fatalf("RenderPod() error = %v, want %q", err, tc.wantError)
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}

			var vm kubevirtv1.VirtualMachine
			if err := remote.Get(ctx, client.ObjectKeyFromObject(testExporter), &vm); err != nil {
				t.Fatal(err)
			}
			template := vm.Spec.Template
			if template.Spec.Architecture != tc.wantArchitecture {
				t.Errorf("architecture = %q, want %q", template.Spec.Architecture, tc.wantArchitecture)
			}
			// The target cluster's default machine type for the architecture is
			// the one its emulatedMachines allow.
			if machine := template.Spec.Domain.Machine; machine != nil {
				t.Errorf("machine = %#v, want the target cluster's default", machine)
			}
			if _, enabled := template.ObjectMeta.Labels["jumpstarter.dev/abootqemukvm"]; enabled {
				t.Error("VM selects the abootqemukvm plugin without opting in")
			}

			firmware := template.Spec.Domain.Firmware
			if !tc.wantEFI {
				if firmware != nil {
					t.Fatalf("firmware = %#v, want KubeVirt default", firmware)
				}
				return
			}
			if firmware == nil || firmware.Bootloader == nil || firmware.Bootloader.EFI == nil {
				t.Fatal("created VM does not have an EFI bootloader")
			}
			secureBoot := firmware.Bootloader.EFI.SecureBoot
			if secureBoot == nil || *secureBoot {
				t.Fatal("created EFI VM must explicitly disable Secure Boot")
			}
		})
	}
}

func TestRenderPodAbootqemukvm(t *testing.T) {
	for _, tc := range []struct {
		name      string
		vtcParams *apiextensionsv1.JSON
		override  map[string]any
		wantCores uint32
		wantError string
	}{
		{name: "defaults to Arm64", wantCores: 4},
		{name: "accepts explicit Arm64", override: map[string]any{"architecture": "arm64"}, wantCores: 4},
		{
			name: "rejects AMD64", override: map[string]any{"architecture": "amd64"},
			wantError: "abootqemukvm requires architecture arm64",
		},
		{
			name:      "allows resources.cpu override",
			override:  map[string]any{"resources": map[string]any{"cpu": 2}},
			wantCores: 2,
		},
		{name: "rejects UEFI", override: map[string]any{"uefi": true}, wantError: "cannot be combined with uefi"},
		{name: "rejects non-boolean opt-in", override: map[string]any{"abootqemukvm": "true"}, wantError: "must be a boolean"},
		{
			name:      "rejects legacy image configuration",
			override:  map[string]any{"abootqemukvmHookImage": "registry.test/legacy-hook:arm64"},
			wantError: "replace abootqemukvmHookImage",
		},
		{name: "rejects insufficient RAM", override: map[string]any{
			"resources": map[string]any{"memory": "2Gi"},
		}, wantError: "requires at least 4Gi"},
		{
			name:      "rejects opt-in when the VirtualTargetClass disables it",
			vtcParams: &apiextensionsv1.JSON{Raw: []byte(`{"abootqemukvm":false}`)},
			wantError: "must be enabled by the VirtualTargetClass",
		},
		{
			name:      "rejects opt-in when the VirtualTargetClass omits it",
			vtcParams: &apiextensionsv1.JSON{},
			wantError: "must be enabled by the VirtualTargetClass",
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			prov, vtc, remote := newRemoteTestProvisionerWithRemote(t)
			if tc.vtcParams != nil {
				if len(tc.vtcParams.Raw) > 0 {
					vtc.Spec.Parameters = tc.vtcParams
				}
			} else {
				vtc.Spec.Parameters = &apiextensionsv1.JSON{
					Raw: []byte(`{"abootqemukvm":true}`),
				}
			}
			exporterSet := &virtualtargetv1alpha1.ExporterSet{
				ObjectMeta: metav1.ObjectMeta{Name: "test-set", Namespace: "test-ns"},
			}
			params := map[string]any{
				"namespace":    "test-ns",
				"abootqemukvm": true,
				"storage":      map[string]any{"type": "dataVolume"},
			}
			maps.Copy(params, tc.override)
			ctx := context.Background()
			_, err := prov.RenderPod(ctx, exporterSet, vtc, params, nil, testExporter)
			if tc.wantError != "" {
				if err == nil || !strings.Contains(err.Error(), tc.wantError) {
					t.Fatalf("RenderPod() error = %v, want %q", err, tc.wantError)
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}

			var vm kubevirtv1.VirtualMachine
			if err := remote.Get(ctx, client.ObjectKeyFromObject(testExporter), &vm); err != nil {
				t.Fatal(err)
			}
			template := vm.Spec.Template
			if template.Spec.Architecture != "arm64" || template.Spec.Domain.CPU.Cores != tc.wantCores {
				t.Fatalf("want Arm64 VM with %d cores, got %q and %d", tc.wantCores, template.Spec.Architecture, template.Spec.Domain.CPU.Cores)
			}
			if template.ObjectMeta.Labels["jumpstarter.dev/abootqemukvm"] != "true" {
				t.Fatalf("VM does not select the abootqemukvm plugin: %v", template.ObjectMeta.Labels)
			}
			if _, hasLegacyHook := template.ObjectMeta.Annotations["hooks.kubevirt.io/hookSidecars"]; hasLegacyHook {
				t.Fatal("VM still requests the deprecated hook sidecar")
			}
		})
	}
}

func TestAbootHookScript(t *testing.T) {
	python3, err := exec.LookPath("python3")
	if err != nil {
		t.Skip("python3 not installed")
	}
	cmd := exec.CommandContext(t.Context(), python3, "-B", "-m", "unittest", "discover", "-s", "aboot-hook", "-p", "test_aboot.py", "-v")
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("aboot-hook unit tests failed: %v\n%s", err, out)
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
		context.Background(), vtc, &KubevirtParams{remoteObjects: remoteObjects{Namespace: "remote-ns"}}, "test-vm-ssh", 22000,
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
		context.Background(), vtc, &KubevirtParams{remoteObjects: remoteObjects{Namespace: "remote-ns"}}, "test-vm-ssh", 22000,
	); err == nil {
		t.Fatal("expected error while LoadBalancer has no ingress address")
	}
}

func TestCleanup_retainPolicyPreservesRemoteResources(t *testing.T) {
	scheme := runtime.NewScheme()
	if err := virtualtargetv1alpha1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	vtc := &virtualtargetv1alpha1.VirtualTargetClass{
		ObjectMeta: metav1.ObjectMeta{Name: "kubevirt-class", Namespace: "test-ns"},
		Spec: virtualtargetv1alpha1.VirtualTargetClassSpec{
			Provisioner:   ProvisionerName,
			ReclaimPolicy: virtualtargetv1alpha1.ReclaimPolicyRetain,
		},
	}
	managementClient := fake.NewClientBuilder().WithScheme(scheme).WithObjects(vtc).Build()
	prov := New("dev", managementClient)
	exporterSet := &virtualtargetv1alpha1.ExporterSet{
		ObjectMeta: metav1.ObjectMeta{Name: "test-set", Namespace: "test-ns"},
		Spec: virtualtargetv1alpha1.ExporterSetSpec{
			VirtualTargetClassName: "kubevirt-class",
		},
	}

	if err := prov.Cleanup(context.Background(), exporterSet, testExporter); err != nil {
		t.Fatalf("Cleanup() error = %v", err)
	}
}

func TestCleanup_deletesRemoteObjectsWhenBootParametersAreInvalid(t *testing.T) {
	scheme := runtime.NewScheme()
	if err := corev1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	if err := virtualtargetv1alpha1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	// An edit after the VM was created made the boot parameters invalid together.
	vtc := &virtualtargetv1alpha1.VirtualTargetClass{
		ObjectMeta: metav1.ObjectMeta{Name: "kubevirt-class", Namespace: "test-ns"},
		Spec: virtualtargetv1alpha1.VirtualTargetClassSpec{
			Provisioner:          ProvisionerName,
			CredentialsSecretRef: &corev1.LocalObjectReference{Name: "credentials"},
			Parameters: &apiextensionsv1.JSON{Raw: []byte(
				`{"namespace":"remote-ns","abootqemukvm":true,"uefi":true,"sshAccess":"NodePort","forwardPorts":{"adb":6520}}`,
			)},
		},
	}
	secret := &corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "credentials", Namespace: "test-ns"}}
	managementClient := fake.NewClientBuilder().WithScheme(scheme).WithObjects(vtc, secret).Build()
	guestObjects := []client.Object{
		&kubevirtv1.VirtualMachine{ObjectMeta: metav1.ObjectMeta{Name: "test-vm", Namespace: "remote-ns"}},
		&corev1.Service{ObjectMeta: metav1.ObjectMeta{Name: "test-vm-ssh", Namespace: "remote-ns"}},
		&corev1.Service{ObjectMeta: metav1.ObjectMeta{Name: "test-vm-adb", Namespace: "remote-ns"}},
	}
	remoteClient := fake.NewClientBuilder().WithScheme(remoteScheme()).WithObjects(guestObjects...).Build()
	var storedSecret corev1.Secret
	if err := managementClient.Get(context.Background(), client.ObjectKeyFromObject(secret), &storedSecret); err != nil {
		t.Fatal(err)
	}
	prov := New("dev", managementClient)
	prov.remoteClients.set("test-ns/kubevirt-class/"+storedSecret.ResourceVersion, remoteClient)
	exporterSet := &virtualtargetv1alpha1.ExporterSet{
		ObjectMeta: metav1.ObjectMeta{Name: "test-set", Namespace: "test-ns"},
		Spec:       virtualtargetv1alpha1.ExporterSetSpec{VirtualTargetClassName: "kubevirt-class"},
	}

	if err := prov.Cleanup(context.Background(), exporterSet, testExporter); err != nil {
		t.Fatalf("Cleanup() error = %v", err)
	}
	for _, obj := range guestObjects {
		if err := remoteClient.Get(context.Background(), client.ObjectKeyFromObject(obj), obj); !apierrors.IsNotFound(err) {
			t.Errorf("remote %T %s still present after Cleanup (err = %v)", obj, obj.GetName(), err)
		}
	}
}

func TestObserverUsesIndependentRemoteClient(t *testing.T) {
	scheme := runtime.NewScheme()
	if err := corev1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	kubeconfig, err := clientcmd.Write(clientcmdapi.Config{
		Clusters:       map[string]*clientcmdapi.Cluster{"remote": {Server: "https://127.0.0.1:6443"}},
		Contexts:       map[string]*clientcmdapi.Context{"remote": {Cluster: "remote"}},
		CurrentContext: "remote",
	})
	if err != nil {
		t.Fatal(err)
	}
	secret := &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{Name: "credentials", Namespace: "test-ns"},
		Data:       map[string][]byte{"kubeconfig": kubeconfig},
	}
	managementClient := fake.NewClientBuilder().WithScheme(scheme).WithObjects(secret).Build()
	vtc := &virtualtargetv1alpha1.VirtualTargetClass{
		ObjectMeta: metav1.ObjectMeta{Name: "kubevirt-class", Namespace: "test-ns"},
		Spec: virtualtargetv1alpha1.VirtualTargetClassSpec{
			Provisioner:          ProvisionerName,
			CredentialsSecretRef: &corev1.LocalObjectReference{Name: secret.Name},
		},
	}

	prov := New("dev", managementClient)
	ctx := context.Background()
	mainClient, err := prov.getRemoteClient(ctx, vtc)
	if err != nil {
		t.Fatalf("getRemoteClient() error = %v", err)
	}
	observerClient, err := prov.getObserverRemoteClient(ctx, vtc)
	if err != nil {
		t.Fatalf("getObserverRemoteClient() error = %v", err)
	}
	if mainClient == observerClient {
		t.Fatal("observer and provisioner shared the same remote client instance")
	}
	observerClientAgain, err := prov.getObserverRemoteClient(ctx, vtc)
	if err != nil {
		t.Fatalf("second getObserverRemoteClient() error = %v", err)
	}
	if observerClientAgain != observerClient {
		t.Fatal("observer remote client was not cached across calls")
	}
}

// --- helpers ---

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
	secret := &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{Name: "credentials", Namespace: "test-ns"},
	}
	managementClient := fake.NewClientBuilder().WithScheme(scheme).WithObjects(secret).Build()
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
