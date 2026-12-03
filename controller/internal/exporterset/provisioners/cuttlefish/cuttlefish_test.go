package cuttlefish

import (
	"context"
	"encoding/json"
	"fmt"
	"slices"
	"strings"
	"testing"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	virtualtargetv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/virtualtarget/v1alpha1"
	corev1 "k8s.io/api/core/v1"
	apiextensionsv1 "k8s.io/apiextensions-apiserver/pkg/apis/apiextensions/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

func TestProvisionerName(t *testing.T) {
	if got := New("dev").Name(); got != ProvisionerName {
		t.Fatalf("Name() = %q, want %q", got, ProvisionerName)
	}
}

func TestRenderPod(t *testing.T) {
	pod := renderTestPod(t, map[string]any{"fetch_images": true})
	names := make([]string, 0, len(pod.Spec.InitContainers))
	for _, container := range pod.Spec.InitContainers {
		names = append(names, container.Name)
	}
	want := []string{"fetch-images", "fix-cuttlefish-permissions", runtimeContainerName, gateContainerName}
	if fmt.Sprint(names) != fmt.Sprint(want) {
		t.Fatalf("init containers = %v, want %v", names, want)
	}
	runtime := initContainer(t, pod, runtimeContainerName)
	if runtime.RestartPolicy == nil || *runtime.RestartPolicy != corev1.ContainerRestartPolicyAlways {
		t.Fatal("runtime must be a native sidecar")
	}
	if runtime.SecurityContext == nil || runtime.SecurityContext.Privileged == nil || !*runtime.SecurityContext.Privileged {
		t.Fatal("Cuttlefish runtime must be privileged")
	}
	permissions := initContainer(t, pod, "fix-cuttlefish-permissions")
	if permissions.SecurityContext == nil || permissions.SecurityContext.RunAsUser == nil || *permissions.SecurityContext.RunAsUser != 0 {
		t.Fatal("chown init container must run as UID 0")
	}
	if len(pod.Spec.Containers) != 1 || pod.Spec.Containers[0].Name != "exporter" {
		t.Fatalf("containers = %#v", pod.Spec.Containers)
	}
	exporter := pod.Spec.Containers[0]
	if !hasEnv(exporter.Env, "HOME", "/tmp") {
		t.Errorf("exporter HOME = %#v, want /tmp", exporter.Env)
	}
	if exporter.Command[6] != hostOrchestratorURL {
		t.Errorf("exporter endpoint = %q", exporter.Command[6])
	}
	if pod.Spec.RestartPolicy != corev1.RestartPolicyNever {
		t.Error("Pod must not restart the exporter in place")
	}
	if !hasVolume(pod.Spec.Volumes, "kvm", "/dev/kvm") || !hasVolume(pod.Spec.Volumes, "tun", "/dev/net/tun") {
		t.Fatalf("device volumes missing: %#v", pod.Spec.Volumes)
	}
}

func TestRenderPod_rejectsFetchingIntoClaim(t *testing.T) {
	_, err := New("dev").RenderPod(context.Background(), testExporterSet(), &virtualtargetv1alpha1.VirtualTargetClass{}, map[string]any{
		"fetch_images":         true,
		"image_volume_claim":   "cuttlefish-images",
		"runtime_privileged":   true,
		"service_account_name": "cuttlefish-runtime",
	}, nil, nil)
	if err == nil {
		t.Fatal("RenderPod() succeeded; want an error for fetch_images with image_volume_claim")
	}
}

func TestRenderPodDeviceResources(t *testing.T) {
	for _, devices := range []map[string]any{
		{"kvm": "devices.example.com/kvm"},
		{"kvm": "devices.example.com/kvm", "tun": "devices.example.com/tun", "vhost-net": "devices.example.com/vhost-net"},
	} {
		limits := corev1.ResourceList{}
		for _, name := range devices {
			limits[corev1.ResourceName(name.(string))] = resource.MustParse("1")
		}
		vtc := &virtualtargetv1alpha1.VirtualTargetClass{Spec: virtualtargetv1alpha1.VirtualTargetClassSpec{
			Scheduling: &virtualtargetv1alpha1.SchedulingSpec{
				Resources: &corev1.ResourceRequirements{Limits: limits},
			},
		}}
		pod, err := New("dev").RenderPod(context.Background(), testExporterSet(), vtc, map[string]any{
			"fetch_images": true, "runtime_privileged": true, "service_account_name": "cuttlefish-runtime",
			"device_resources": devices,
		}, nil, nil)
		if err != nil {
			t.Fatal(err)
		}
		runtime := initContainer(t, pod, runtimeContainerName)
		for device, path := range map[string]string{"kvm": "/dev/kvm", "tun": "/dev/net/tun", "vhost-net": "/dev/vhost-net"} {
			_, mapped := devices[device]
			if hasVolume(pod.Spec.Volumes, device, path) == mapped {
				t.Fatalf("unexpected hostPath for %s (plugin=%v)", device, mapped)
			}
			hasMount := slices.ContainsFunc(runtime.VolumeMounts, func(m corev1.VolumeMount) bool { return m.Name == device })
			if hasMount == mapped {
				t.Fatalf("unexpected mount for %s (plugin=%v)", device, mapped)
			}
		}
		for name, quantity := range limits {
			got := runtime.Resources.Limits[name]
			if got.Cmp(quantity) != 0 {
				t.Fatalf("lost device resource %s", name)
			}
		}
	}
}

func TestRenderPodRejectsInvalidDeviceResources(t *testing.T) {
	for _, devices := range []any{
		"plugin", map[string]any{"unknown": "devices.example.com/kvm"},
		map[string]any{"kvm": true}, map[string]any{"kvm": "cpu"},
		map[string]any{"kvm": "devices.example.com/kvm"},
	} {
		_, err := New("dev").RenderPod(context.Background(), testExporterSet(), &virtualtargetv1alpha1.VirtualTargetClass{},
			map[string]any{
				"fetch_images": true, "runtime_privileged": true, "service_account_name": "cuttlefish-runtime",
				"device_resources": devices,
			}, nil, nil)
		if err == nil {
			t.Fatalf("accepted invalid or unrequested device resources: %v", devices)
		}
	}
}

func TestRenderPod_privateImageCopy(t *testing.T) {
	pod := renderTestPod(t, map[string]any{"image_volume_claim": "images"})
	for _, volume := range pod.Spec.Volumes {
		if volume.PersistentVolumeClaim != nil && !volume.PersistentVolumeClaim.ReadOnly {
			t.Fatal("source claim is writable")
		}
		if volume.Name == "cvd-images" && volume.EmptyDir == nil {
			t.Fatal("missing private image volume")
		}
	}
	copy := pod.Spec.InitContainers[0]
	if copy.Name != "copy-images" || !copy.VolumeMounts[0].ReadOnly || copy.VolumeMounts[1].ReadOnly {
		t.Fatal("invalid copy mounts")
	}
	for _, container := range pod.Spec.InitContainers[1:] {
		for _, mount := range container.VolumeMounts {
			if mount.Name == "image-source" {
				t.Fatalf("%s can access shared source", container.Name)
			}
		}
	}
}

func TestRenderPod_healthGate(t *testing.T) {
	pod := renderTestPod(t, map[string]any{"fetch_images": true})
	gate := pod.Spec.InitContainers[len(pod.Spec.InitContainers)-1]
	if gate.Name != gateContainerName || gate.Command[3] != "--wait" || gate.Command[4] != hostOrchestratorURL {
		t.Fatalf("missing API startup gate: %#v", gate.Command)
	}
	if gate.Image != pod.Spec.Containers[0].Image {
		t.Fatal("gate must run in the exporter image")
	}
	probe := pod.Spec.Containers[0].LivenessProbe
	if probe == nil || probe.Exec.Command[2] != "jumpstarter_driver_cuttlefish.health" || probe.Exec.Command[3] != healthStatePath {
		t.Fatal("missing runtime failure detection")
	}
	if !hasMount(pod.Spec.Containers[0].VolumeMounts, "cvd-state", runtimeIDMount) {
		t.Fatal("exporter cannot read the runtime marker")
	}
}

func TestRenderPod_storageBudgets(t *testing.T) {
	pod := renderTestPod(t, map[string]any{"fetch_images": true, "storage": map[string]any{"imageSize": "8Gi", "stateSize": "4Gi", "tmpSize": "2Gi"}})
	total := resource.MustParse("1Gi")
	for _, volume := range pod.Spec.Volumes {
		if volume.EmptyDir != nil {
			if volume.EmptyDir.SizeLimit == nil {
				t.Fatalf("%s has no budget", volume.Name)
			}
			total.Add(*volume.EmptyDir.SizeLimit)
		}
	}
	if total.Cmp(resource.MustParse("15Gi")) != 0 {
		t.Fatalf("volume total = %s", total.String())
	}
	for _, name := range []string{"fetch-images", runtimeContainerName} {
		container := initContainer(t, pod, name)
		request := container.Resources.Requests[corev1.ResourceEphemeralStorage]
		limit := container.Resources.Limits[corev1.ResourceEphemeralStorage]
		if request.Cmp(total) != 0 || limit.Cmp(total) != 0 {
			t.Fatalf("%s storage does not cover volumes: %v", name, container.Resources)
		}
	}
}

func TestStorageValidation(t *testing.T) {
	for _, value := range []any{"", "0", "-1Gi", "invalid", 42} {
		_, err := resolveStorageConfig(map[string]any{"fetch_images": true, "storage": map[string]any{"imageSize": value}})
		if err == nil {
			t.Fatalf("accepted invalid size %v", value)
		}
	}
	if _, err := resolveStorageConfig(map[string]any{"fetch_images": true, "storage": "invalid"}); err == nil {
		t.Fatal("accepted non-object storage")
	}
	budget := resource.MustParse("10Gi")
	for _, resources := range []corev1.ResourceRequirements{
		{Requests: corev1.ResourceList{corev1.ResourceEphemeralStorage: resource.MustParse("1Gi")}},
		{Limits: corev1.ResourceList{corev1.ResourceEphemeralStorage: resource.MustParse("1Gi")}},
		{Requests: corev1.ResourceList{corev1.ResourceEphemeralStorage: resource.MustParse("20Gi")}, Limits: corev1.ResourceList{corev1.ResourceEphemeralStorage: budget}},
	} {
		if reserveStorage(&resources, budget) == nil {
			t.Fatal("accepted insufficient or inconsistent storage")
		}
	}
}

// Flashing renames new images into the image volume from the exporter, which
// runs as neither root nor cvd_user: the volume must be writable for a group
// the exporter's processes actually have, for both image sources.
func TestExporterCanReplaceImages(t *testing.T) {
	for _, params := range []map[string]any{{"fetch_images": true}, {"image_volume_claim": "cuttlefish-images"}} {
		pod := renderTestPod(t, params)
		exporter := pod.Spec.Containers[0]
		var mount *corev1.VolumeMount
		for i := range exporter.VolumeMounts {
			if exporter.VolumeMounts[i].Name == "cvd-images" {
				mount = &exporter.VolumeMounts[i]
			}
		}
		if mount == nil || mount.MountPath != fetchPath || mount.ReadOnly {
			t.Fatalf("%v: exporter image mount = %#v, want writable %s", params, mount, fetchPath)
		}
		if exporter.SecurityContext != nil && exporter.SecurityContext.RunAsGroup != nil {
			t.Errorf("%v: exporter primary group overridden; the image's default group must stay", params)
		}
		if pod.Spec.SecurityContext == nil || len(pod.Spec.SecurityContext.SupplementalGroups) != 1 {
			t.Fatalf("%v: pod supplemental groups = %#v, want the image volume's group", params, pod.Spec.SecurityContext)
		}
		permissions := initContainer(t, pod, "fix-cuttlefish-permissions").Command[2]
		grant := fmt.Sprintf("chgrp %d %s && chmod 2775 %s", pod.Spec.SecurityContext.SupplementalGroups[0], fetchPath, fetchPath)
		if !strings.Contains(permissions, grant) {
			t.Errorf("%v: permissions command %q does not grant the exporter's group (%q)", params, permissions, grant)
		}
	}
}

func enrichExporterExportForTest(
	drivers []virtualtargetv1alpha1.DriverConfig,
	mergedParameters map[string]any,
) ([]virtualtargetv1alpha1.DriverConfig, error) {
	return New("dev").EnrichExporterExport(context.Background(), nil, drivers, mergedParameters, nil)
}

func TestEnrichExporterExport(t *testing.T) {
	drivers := []virtualtargetv1alpha1.DriverConfig{
		{Name: "cuttlefish", Type: cuttlefishDriverType},
		{Name: "netsim", Type: netsimDriverType},
		{Name: "bt_peer", Type: btPeerDriverType},
	}
	result, err := enrichExporterExportForTest(drivers, map[string]any{
		"default_build": "aosp/test",
		"gpu_mode":      "none",
		"storage":       map[string]any{"imageSize": "16Gi"},
	})
	if err != nil {
		t.Fatal(err)
	}

	cuttlefish := configFor(t, result[0])
	if cuttlefish["host"] != "127.0.0.1" || cuttlefish["port"] != float64(hostOrchestratorPort) || cuttlefish["scheme"] != "http" {
		t.Errorf("Cuttlefish endpoint = %#v", cuttlefish)
	}
	// The flasher writes where env_config loads images from, and stays under the volume's limit.
	if cuttlefish["images_dir"] != fetchPath || cuttlefish["images_volume_limit"] != float64(16<<30) {
		t.Errorf("flashing config = %v, %v; want %s, 16Gi", cuttlefish["images_dir"], cuttlefish["images_volume_limit"], fetchPath)
	}
	if fmt.Sprint(cuttlefish["health_ports"]) != fmt.Sprint([]any{float64(netsimPort), float64(hciPort)}) {
		t.Errorf("health_ports = %v", cuttlefish["health_ports"])
	}
	envConfig := cuttlefish["env_config"].(map[string]any)
	instance := envConfig["instances"].([]any)[0].(map[string]any)
	graphics := instance["graphics"].(map[string]any)
	if graphics["gpu_mode"] != "none" {
		t.Errorf("gpu_mode = %v", graphics["gpu_mode"])
	}
	vm := instance["vm"].(map[string]any)
	if vm["cpus"] != float64(defaultVMCPUs) || vm["memory_mb"] != float64(defaultVMMemoryMB) {
		t.Errorf("vm config = %#v", vm)
	}

	netsim := configFor(t, result[1])
	if netsim["host"] != "127.0.0.1" || netsim["port"] != float64(netsimPort) {
		t.Errorf("netsim config = %#v", netsim)
	}
	btPeer := configFor(t, result[2])
	if btPeer["transport"] != fmt.Sprintf("tcp-client:127.0.0.1:%d", hciPort) {
		t.Errorf("bt_peer config = %#v", btPeer)
	}
}

func TestEnrichExporterExportDefaultsPodSafeGraphicsAndVM(t *testing.T) {
	result, err := enrichExporterExportForTest([]virtualtargetv1alpha1.DriverConfig{
		{Name: "cuttlefish", Type: cuttlefishDriverType},
	}, nil)
	if err != nil {
		t.Fatal(err)
	}
	config := configFor(t, result[0])
	envConfig := config["env_config"].(map[string]any)
	instance := envConfig["instances"].([]any)[0].(map[string]any)
	graphics := instance["graphics"].(map[string]any)
	if graphics["gpu_mode"] != defaultGPUMode {
		t.Errorf("gpu_mode = %v, want %q", graphics["gpu_mode"], defaultGPUMode)
	}
}

// The same parameters must always name the same invalid size; map iteration
// would pick a different one from call to call.
func TestStorageErrorsNameSizesInAFixedOrder(t *testing.T) {
	parameters := map[string]any{"storage": map[string]any{"imageSize": 5, "stateSize": "-1Gi", "tmpSize": "lots"}}
	for range 20 {
		_, _, _, err := resolveVolumeSizes(parameters)
		if err == nil || !strings.Contains(err.Error(), "parameters.storage.imageSize ") {
			t.Fatalf("error = %v, want parameters.storage.imageSize reported first", err)
		}
	}
}

func TestEnrichExporterExportRejectsExternalEndpoints(t *testing.T) {
	for _, config := range []map[string]any{
		{"host": "custom-host"}, {"port": 9999}, {"instance_num": 2}, {"scheme": "https"},
		{"images_dir": "/var/tmp/cvd"}, {"images_volume_limit": 1 << 40},
		// A CVD loading images from anywhere but the image volume would not boot what a lessee flashed.
		{"env_config": map[string]any{"instances": []any{map[string]any{"disk": map[string]any{"default_build": "/elsewhere"}}}}},
		{"env_config": map[string]any{"instances": []any{map[string]any{"disk": map[string]any{"super": map[string]any{"system": "/x"}}}}}},
		{"env_config": map[string]any{"instances": []any{map[string]any{"boot": map[string]any{"kernel": map[string]any{"build": "@ab/k"}}}}}},
	} {
		driver := virtualtargetv1alpha1.DriverConfig{Name: "cuttlefish", Type: cuttlefishDriverType, Config: mustJSON(config)}
		if _, err := enrichExporterExportForTest([]virtualtargetv1alpha1.DriverConfig{driver}, nil); err == nil {
			t.Errorf("accepted external endpoint %v", config)
		}
	}
	// Restating the pinned values is fine, including as JSON numbers or with a trailing slash.
	driver := virtualtargetv1alpha1.DriverConfig{Name: "cuttlefish", Type: cuttlefishDriverType, Config: mustJSON(map[string]any{
		"host": "127.0.0.1", "port": 2081.0, "instance_num": 1, "scheme": "http",
		"env_config": map[string]any{"instances": []any{map[string]any{"disk": map[string]any{"default_build": fetchPath + "/"}}}},
	})}
	if _, err := enrichExporterExportForTest([]virtualtargetv1alpha1.DriverConfig{driver}, nil); err != nil {
		t.Fatal(err)
	}
}

func TestEnrichExporterExportPinsSimulatorEndpoints(t *testing.T) {
	cuttlefish := virtualtargetv1alpha1.DriverConfig{Name: "cuttlefish", Type: cuttlefishDriverType}
	for _, driver := range []virtualtargetv1alpha1.DriverConfig{
		{Name: "netsim", Type: netsimDriverType, Config: mustJSON(map[string]any{"host": "netsim.example.com"})},
		{Name: "netsim", Type: netsimDriverType, Config: mustJSON(map[string]any{"port": 9999})},
		{Name: "bt_peer", Type: btPeerDriverType, Config: mustJSON(map[string]any{"transport": "tcp-client:10.0.0.1:7300"})},
	} {
		if _, err := enrichExporterExportForTest([]virtualtargetv1alpha1.DriverConfig{cuttlefish, driver}, nil); err == nil {
			t.Errorf("accepted external %s endpoint", driver.Name)
		}
	}
	// Restating the in-Pod endpoints, and unrelated keys, stay accepted.
	drivers := []virtualtargetv1alpha1.DriverConfig{
		cuttlefish,
		{Name: "netsim", Type: netsimDriverType, Config: mustJSON(map[string]any{"host": "127.0.0.1", "port": 7681.0})},
		{Name: "bt_peer", Type: btPeerDriverType, Config: mustJSON(map[string]any{"address": "00:11:22:33:44:55"})},
	}
	result, err := enrichExporterExportForTest(drivers, nil)
	if err != nil {
		t.Fatal(err)
	}
	if btPeer := configFor(t, result[2]); btPeer["address"] != "00:11:22:33:44:55" ||
		btPeer["transport"] != fmt.Sprintf("tcp-client:127.0.0.1:%d", hciPort) {
		t.Errorf("bt_peer config = %#v", btPeer)
	}
}

func TestManagedContract(t *testing.T) {
	for _, config := range []map[string]any{
		{"env_config": map[string]any{"instances": []any{map[string]any{}, map[string]any{}}}},
		{"env_config": map[string]any{"instances": "invalid"}},
		{"env_config": map[string]any{"instances": []any{}}},
		{"env_config": map[string]any{"instances": []any{nil}}},
		{"env_config": "invalid"},
		{"env_config": map[string]any{"netsim_bt": false}},
		{"env_config": map[string]any{"instances": []any{map[string]any{"vm": map[string]any{"memory_mb": -1}}}}},
		{"env_config": map[string]any{"instances": []any{map[string]any{"vm": map[string]any{"crosvm": map[string]any{"vhost_user_vsock": "false"}}}}}},
		{"env_config": map[string]any{"instances": []any{map[string]any{"vm": map[string]any{"qemu": map[string]any{}}}}}},
		{"env_config": map[string]any{"instances": []any{map[string]any{"vm": map[string]any{"gem5": map[string]any{}}}}}},
		{"env_config": map[string]any{"instances": []any{map[string]any{"vm": map[string]any{"crosvm": map[string]any{"vhost_user_vsock": true}}}}}},
	} {
		driver := virtualtargetv1alpha1.DriverConfig{Name: "cuttlefish", Type: cuttlefishDriverType, Config: mustJSON(config)}
		if _, err := enrichExporterExportForTest([]virtualtargetv1alpha1.DriverConfig{driver}, nil); err == nil {
			t.Errorf("accepted %v", config)
		}
	}
	drivers := testExporterSet().Spec.Template.Spec.Drivers
	if _, err := enrichExporterExportForTest(nil, nil); err == nil {
		t.Fatal("accepted missing Cuttlefish driver")
	}
	if _, err := enrichExporterExportForTest(append(drivers, drivers[0]), nil); err == nil {
		t.Fatal("accepted multiple Cuttlefish drivers")
	}
	for _, params := range []map[string]any{{"vm_memory_mb": 12.5}, {"vm_cpus": "4"}, {"vm_cpus": 0}} {
		if _, err := enrichExporterExportForTest(drivers, params); err == nil {
			t.Fatalf("accepted guest parameters %v", params)
		}
	}
	enriched, err := enrichExporterExportForTest(drivers, nil)
	if err != nil {
		t.Fatal(err)
	}
	config := configFor(t, enriched[0])
	envConfig := config["env_config"].(map[string]any)
	vm := envConfig["instances"].([]any)[0].(map[string]any)["vm"].(map[string]any)
	if config["managed"] != true || envConfig["netsim_bt"] != true || vm["crosvm"].(map[string]any)["vhost_user_vsock"] != "true" {
		t.Fatalf("missing managed isolation: %v", config)
	}
}

func TestGuestSpecPrefersTemplateValues(t *testing.T) {
	driver := virtualtargetv1alpha1.DriverConfig{Name: "cuttlefish", Type: cuttlefishDriverType, Config: mustJSON(map[string]any{
		"env_config": map[string]any{"instances": []any{map[string]any{"vm": map[string]any{"cpus": 2}}}},
	})}
	_, guest, err := enrichDrivers([]virtualtargetv1alpha1.DriverConfig{driver}, map[string]any{"vm_cpus": 8, "vm_memory_mb": 4096})
	if err != nil {
		t.Fatal(err)
	}
	if guest != (guestSpec{cpus: 2, memoryMB: 4096}) {
		t.Fatalf("guest = %+v", guest)
	}
}

func TestRuntimeMemory(t *testing.T) {
	for _, tc := range []struct {
		name, memory, request, limit, want string
		invalid                            bool
	}{
		{name: "default", want: "10Gi"},
		{name: "small limit", limit: "1Gi", invalid: true},
		{name: "small request", request: "8Gi", invalid: true},
		{name: "override", memory: "16384", want: "18Gi"},
		{name: "override limit", memory: "16384", limit: "10Gi", invalid: true},
		{name: "request exceeds limit", request: "12Gi", limit: "10Gi", invalid: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			es := testExporterSet()
			if tc.memory != "" {
				es.Spec.Template.Spec.Drivers[0].Config = &apiextensionsv1.JSON{Raw: []byte(`{"env_config":{"instances":[{"vm":{"memory_mb":` + tc.memory + `}}]}}`)}
			}
			resources := &corev1.ResourceRequirements{Requests: corev1.ResourceList{}, Limits: corev1.ResourceList{}}
			if tc.request != "" {
				resources.Requests[corev1.ResourceMemory] = resource.MustParse(tc.request)
			}
			if tc.limit != "" {
				resources.Limits[corev1.ResourceMemory] = resource.MustParse(tc.limit)
			}
			vtc := &virtualtargetv1alpha1.VirtualTargetClass{Spec: virtualtargetv1alpha1.VirtualTargetClassSpec{Scheduling: &virtualtargetv1alpha1.SchedulingSpec{Resources: resources}}}
			pod, err := New("dev").RenderPod(context.Background(), es, vtc, map[string]any{"runtime_privileged": true, "service_account_name": "cuttlefish-runtime", "fetch_images": true}, nil, nil)
			if tc.invalid {
				if err == nil {
					t.Fatal("accepted invalid resources")
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			runtime := initContainer(t, pod, runtimeContainerName)
			if runtime.Resources.Requests.Memory().Cmp(resource.MustParse(tc.want)) != 0 {
				t.Fatalf("memory = %s, want %s", runtime.Resources.Requests.Memory(), tc.want)
			}
		})
	}
}

func TestPodIsolation(t *testing.T) {
	es := testExporterSet()
	pod := renderTestPod(t, map[string]any{"fetch_images": true})
	policy := New("dev").RenderNetworkPolicy(es)
	if policy.Spec.PodSelector.MatchLabels[isolationLabel] != pod.Labels[isolationLabel] || len(policy.Spec.Ingress) != 0 || len(policy.Spec.PolicyTypes) != 1 || policy.Spec.PolicyTypes[0] != "Ingress" {
		t.Fatalf("incorrect isolation policy: %#v", policy.Spec)
	}
	if pod.Spec.ServiceAccountName != "cuttlefish-runtime" || pod.Spec.AutomountServiceAccountToken == nil || *pod.Spec.AutomountServiceAccountToken {
		t.Fatal("workload service account not isolated")
	}
	for _, volume := range pod.Spec.Volumes {
		if volume.HostPath != nil && volume.HostPath.Path == "/dev/vhost-vsock" {
			t.Fatal("kernel VSOCK device mounted")
		}
	}
	for _, params := range []map[string]any{
		{"fetch_images": true, "service_account_name": "cuttlefish-runtime", "runtime_privileged": false},
		{"fetch_images": true, "service_account_name": "cuttlefish-runtime"},
		{"fetch_images": true, "runtime_privileged": true},
		{"fetch_images": true, "runtime_privileged": true, "service_account_name": "default"},
		{"fetch_images": true, "runtime_privileged": true, "service_account_name": "Invalid_Name"},
	} {
		if _, err := New("dev").RenderPod(context.Background(), es, &virtualtargetv1alpha1.VirtualTargetClass{}, params, nil, nil); err == nil {
			t.Fatalf("accepted %v", params)
		}
	}
	es.Spec.RecycleStrategy = virtualtargetv1alpha1.RecycleStrategyInPlaceReuse
	if _, err := New("dev").RenderPod(context.Background(), es, &virtualtargetv1alpha1.VirtualTargetClass{}, map[string]any{
		"fetch_images": true, "runtime_privileged": true, "service_account_name": "cuttlefish-runtime",
	}, nil, nil); err == nil {
		t.Fatal("accepted InPlaceReuse")
	}
}

func renderTestPod(t *testing.T, params map[string]any) *corev1.Pod {
	t.Helper()
	params["runtime_privileged"] = true
	params["service_account_name"] = "cuttlefish-runtime"
	pod, err := New("dev").RenderPod(context.Background(), testExporterSet(), &virtualtargetv1alpha1.VirtualTargetClass{}, params, nil, nil)
	if err != nil {
		t.Fatal(err)
	}
	return pod
}

func initContainer(t *testing.T, pod *corev1.Pod, name string) corev1.Container {
	t.Helper()
	for _, container := range pod.Spec.InitContainers {
		if container.Name == name {
			return container
		}
	}
	t.Fatalf("init container %q missing", name)
	return corev1.Container{}
}

func configFor(t *testing.T, driver virtualtargetv1alpha1.DriverConfig) map[string]any {
	t.Helper()
	var config map[string]any
	if err := json.Unmarshal(driver.Config.Raw, &config); err != nil {
		t.Fatal(err)
	}
	return config
}

func hasVolume(volumes []corev1.Volume, name, path string) bool {
	for _, volume := range volumes {
		if volume.Name == name && volume.HostPath != nil && volume.HostPath.Path == path {
			return true
		}
	}
	return false
}

func hasMount(mounts []corev1.VolumeMount, name, path string) bool {
	for _, mount := range mounts {
		if mount.Name == name && mount.MountPath == path {
			return true
		}
	}
	return false
}

func hasEnv(env []corev1.EnvVar, name, value string) bool {
	for _, variable := range env {
		if variable.Name == name && variable.Value == value {
			return true
		}
	}
	return false
}

func mustJSON(value any) *apiextensionsv1.JSON {
	raw, err := json.Marshal(value)
	if err != nil {
		panic(err)
	}
	return &apiextensionsv1.JSON{Raw: raw}
}

func testExporterSet() *virtualtargetv1alpha1.ExporterSet {
	return &virtualtargetv1alpha1.ExporterSet{
		ObjectMeta: metav1.ObjectMeta{Name: "cuttlefish", Namespace: "default", UID: "test-uid"},
		Spec:       virtualtargetv1alpha1.ExporterSetSpec{Template: virtualtargetv1alpha1.ExporterSetTemplate{Spec: virtualtargetv1alpha1.ExporterTemplateSpec{Drivers: []virtualtargetv1alpha1.DriverConfig{{Name: "cuttlefish", Type: cuttlefishDriverType}}}}},
	}
}

func TestRenderPod_execBackend(t *testing.T) {
	pod := renderTestPod(t, map[string]any{"fetch_images": true, "backend": "exec"})
	endpoint := "exec://httpcvd@" + launcherSocketPath

	copyExec := pod.Spec.InitContainers[0]
	if copyExec.Name != "copy-jumpstarter-exec" || copyExec.Command[1] != jmpExecBinaryPath ||
		copyExec.Command[2] != sharedMountPath+"/jumpstarter-exec" || copyExec.Image != pod.Spec.Containers[0].Image {
		t.Fatalf("jumpstarter-exec must be staged from the exporter image: %#v", copyExec)
	}
	runtime := initContainer(t, pod, runtimeContainerName)
	script := runtime.Command[2]
	for _, want := range []string{"runtime-id", "service cuttlefish-host-resources start\n", "service cuttlefish-operator start\n", "\ncd " + launcherWorkDir + "\n"} {
		if !strings.Contains(script, want) {
			t.Fatalf("runtime script lacks %q: %q", want, script)
		}
	}
	if strings.Contains(script, "run_services") || strings.Contains(script, "host_orchestrator") || strings.Contains(script, "nginx") {
		t.Fatalf("exec mode must not start Host Orchestrator or nginx: %q", script)
	}
	if !strings.HasSuffix(script, "exec runuser -u "+defaultCvdUser+" -- "+sharedMountPath+"/jumpstarter-exec serve --socket "+launcherSocketPath) {
		t.Fatalf("launcher must drop to the CVD user: %q", script)
	}
	if !hasMount(runtime.VolumeMounts, sharedVolumeName, sharedMountPath) {
		t.Fatalf("runtime lacks the shared volume: %#v", runtime.VolumeMounts)
	}
	gate := initContainer(t, pod, gateContainerName)
	if gate.Command[3] != "--wait" || gate.Command[4] != endpoint || !hasMount(gate.VolumeMounts, sharedVolumeName, sharedMountPath) {
		t.Fatalf("startup gate must wait on the launcher: %#v", gate)
	}

	exporter := pod.Spec.Containers[0]
	if exporter.Command[6] != endpoint {
		t.Fatalf("exporter endpoint = %q, want %q", exporter.Command[6], endpoint)
	}
	if !hasEnv(exporter.Env, "JUMPSTARTER_LAUNCHER_SOCKET", launcherSocketPath) || !hasMount(exporter.VolumeMounts, sharedVolumeName, sharedMountPath) {
		t.Fatalf("exporter must reach the launcher for shutdown: %#v", exporter)
	}

	total := resource.MustParse("1Gi")
	sharedFound := false
	for _, volume := range pod.Spec.Volumes {
		if volume.Name == sharedVolumeName {
			sharedFound = true
			if volume.EmptyDir == nil || volume.EmptyDir.SizeLimit == nil || volume.EmptyDir.SizeLimit.String() != sharedVolumeSizeLimit {
				t.Fatalf("shared volume must be a bounded emptyDir: %#v", volume)
			}
		}
		if volume.EmptyDir != nil {
			total.Add(*volume.EmptyDir.SizeLimit)
		}
	}
	if !sharedFound {
		t.Fatal("shared volume missing")
	}
	if request := runtime.Resources.Requests[corev1.ResourceEphemeralStorage]; request.Cmp(total) != 0 {
		t.Fatalf("storage budget %s does not include the shared volume (%s)", request.String(), total.String())
	}
}

func TestRenderPod_execBackendUsesCvdUserForPermissions(t *testing.T) {
	pod := renderTestPod(t, map[string]any{"fetch_images": true, "backend": "exec", "cvd_user": "cvduser"})
	permissions := initContainer(t, pod, "fix-cuttlefish-permissions")
	if command := permissions.Command[2]; !strings.Contains(command, "chown -R cvduser:cvduser ") {
		t.Fatalf("permissions command must use cvd_user: %q", command)
	}
	if command := permissions.Command[2]; !strings.Contains(command, "chown cvduser:cvduser /shared && chmod 1777 /shared") ||
		!hasMount(permissions.VolumeMounts, sharedVolumeName, sharedMountPath) {
		t.Fatalf("shared directory must be writable by exporter and launcher: %#v", permissions)
	}
	if script := initContainer(t, pod, runtimeContainerName).Command[2]; !strings.Contains(script, "exec runuser -u cvduser -- /shared/jumpstarter-exec serve") {
		t.Fatalf("launcher must run as configured CVD user: %q", script)
	}
}

func TestRenderPod_execBackendLogContext(t *testing.T) {
	exporter := &jumpstarterdevv1alpha1.Exporter{ObjectMeta: metav1.ObjectMeta{Name: "cf-1", Namespace: "lab"}}
	pod, err := New("dev").RenderPod(context.Background(), testExporterSet(), &virtualtargetv1alpha1.VirtualTargetClass{}, map[string]any{
		"fetch_images": true, "backend": "exec", "runtime_privileged": true, "service_account_name": "cuttlefish-runtime",
	}, nil, exporter)
	if err != nil {
		t.Fatal(err)
	}
	if pod.Name != "cf-1" {
		t.Fatalf("pod name = %q", pod.Name)
	}
	runtime := initContainer(t, pod, runtimeContainerName)
	if !hasEnv(runtime.Env, "JUMPSTARTER_EXEC_LOG_FIELDS", "component=exporter,exporter=cf-1,namespace=lab") {
		t.Fatalf("launcher log context missing: %#v", runtime.Env)
	}
}

func TestRenderPod_httpBackendHasNoLauncher(t *testing.T) {
	for _, params := range []map[string]any{
		{"fetch_images": true}, {"fetch_images": true, "backend": "http"}, {"fetch_images": true, "runtime_launcher": false},
	} {
		pod := renderTestPod(t, params)
		for _, volume := range pod.Spec.Volumes {
			if volume.Name == sharedVolumeName {
				t.Fatal("http backend must not add the shared volume")
			}
		}
		exporter := pod.Spec.Containers[0]
		if exporter.Command[6] != hostOrchestratorURL || hasEnv(exporter.Env, "JUMPSTARTER_LAUNCHER_SOCKET", launcherSocketPath) {
			t.Fatalf("http backend must talk to Host Orchestrator only: %#v", exporter)
		}
		if pod.Spec.InitContainers[0].Name == "copy-jumpstarter-exec" {
			t.Fatal("http backend must not stage jumpstarter-exec")
		}
		if !strings.HasSuffix(initContainer(t, pod, runtimeContainerName).Command[2], "exec /root/run_services.sh") {
			t.Fatal("http backend must run the image services")
		}
	}
}

// A driver in the exporter container cannot open the Unix sockets of the
// guest (the wmediumd API socket of the Wi-Fi medium is in the runtime
// container's /tmp). With runtime_launcher, the http backend serves the same
// launcher socket as the exec backend, and the driver runs its helper beside
// the socket through jumpstarter-exec.
func TestRenderPod_httpBackendRuntimeLauncher(t *testing.T) {
	pod := renderTestPod(t, map[string]any{"fetch_images": true, "runtime_launcher": true, "webrtc_turn": true})

	copyExec := pod.Spec.InitContainers[0]
	if copyExec.Name != "copy-jumpstarter-exec" || copyExec.Command[1] != jmpExecBinaryPath ||
		copyExec.Command[2] != sharedMountPath+"/jumpstarter-exec" || copyExec.Image != pod.Spec.Containers[0].Image ||
		!hasMount(copyExec.VolumeMounts, sharedVolumeName, sharedMountPath) {
		t.Fatalf("jumpstarter-exec must be staged from the exporter image: %#v", copyExec)
	}
	permissions := initContainer(t, pod, "fix-cuttlefish-permissions")
	if command := permissions.Command[2]; !strings.Contains(command, "chown httpcvd:httpcvd /shared && chmod 1777 /shared") ||
		!hasMount(permissions.VolumeMounts, sharedVolumeName, sharedMountPath) {
		t.Fatalf("shared directory must be writable by the launcher and readable by the exporter: %#v", permissions)
	}

	runtime := initContainer(t, pod, runtimeContainerName)
	script := runtime.Command[2]
	launcher := "(cd / && exec runuser -u httpcvd -- /shared/jumpstarter-exec serve --socket /shared/launcher.sock) &\n"
	// The launcher runs as the user that owns the CVD's sockets, in the
	// background: Host Orchestrator stays PID 1's job and in control of cvd.
	if !strings.HasSuffix(script, launcher+"exec /root/run_services.sh") {
		t.Fatalf("runtime must start the launcher before the image services: %q", script)
	}
	if !hasMount(runtime.VolumeMounts, sharedVolumeName, sharedMountPath) {
		t.Fatalf("runtime lacks the shared volume: %#v", runtime.VolumeMounts)
	}

	exporter := pod.Spec.Containers[0]
	if !hasEnv(exporter.Env, "JUMPSTARTER_LAUNCHER_SOCKET", launcherSocketPath) ||
		!hasMount(exporter.VolumeMounts, sharedVolumeName, sharedMountPath) {
		t.Fatalf("exporter must reach the launcher: %#v", exporter)
	}
	// The backend is unchanged: the exporter, the gate and the probe use Host Orchestrator.
	if exporter.Command[6] != hostOrchestratorURL {
		t.Fatalf("exporter endpoint = %q, want %q", exporter.Command[6], hostOrchestratorURL)
	}
	gate := initContainer(t, pod, gateContainerName)
	if gate.Command[4] != hostOrchestratorURL || len(gate.VolumeMounts) != 0 {
		t.Fatalf("startup gate must wait on Host Orchestrator only: %#v", gate)
	}

	total := resource.MustParse("1Gi")
	sharedFound := false
	for _, volume := range pod.Spec.Volumes {
		if volume.Name == sharedVolumeName {
			sharedFound = true
			if volume.EmptyDir == nil || volume.EmptyDir.SizeLimit == nil || volume.EmptyDir.SizeLimit.String() != sharedVolumeSizeLimit {
				t.Fatalf("shared volume must be a bounded emptyDir: %#v", volume)
			}
		}
		if volume.EmptyDir != nil {
			total.Add(*volume.EmptyDir.SizeLimit)
		}
	}
	if !sharedFound {
		t.Fatal("shared volume missing")
	}
	if request := runtime.Resources.Requests[corev1.ResourceEphemeralStorage]; request.Cmp(total) != 0 {
		t.Fatalf("storage budget %s does not include the shared volume (%s)", request.String(), total.String())
	}
}

func TestRenderPod_runtimeLauncherLogContext(t *testing.T) {
	exporter := &jumpstarterdevv1alpha1.Exporter{ObjectMeta: metav1.ObjectMeta{Name: "cf-1", Namespace: "lab"}}
	pod, err := New("dev").RenderPod(context.Background(), testExporterSet(), &virtualtargetv1alpha1.VirtualTargetClass{}, map[string]any{
		"fetch_images": true, "runtime_launcher": true, "runtime_privileged": true, "service_account_name": "cuttlefish-runtime",
	}, nil, exporter)
	if err != nil {
		t.Fatal(err)
	}
	if runtime := initContainer(t, pod, runtimeContainerName); !hasEnv(runtime.Env, "JUMPSTARTER_EXEC_LOG_FIELDS", "component=exporter,exporter=cf-1,namespace=lab") {
		t.Fatalf("launcher log context missing: %#v", runtime.Env)
	}
}

// The launcher is for other drivers: the Cuttlefish driver of the http
// backend still talks to Host Orchestrator and gets no launcher_socket.
func TestEnrichExporterExport_runtimeLauncherKeepsHTTPBackend(t *testing.T) {
	drivers := []virtualtargetv1alpha1.DriverConfig{{Name: "cuttlefish", Type: cuttlefishDriverType}}
	enriched, err := New("dev").EnrichExporterExport(context.Background(), nil, drivers, map[string]any{"runtime_launcher": true}, nil)
	if err != nil {
		t.Fatal(err)
	}
	if config := configFor(t, enriched[0]); config["launcher_socket"] != nil || config["cvd_user"] != nil {
		t.Fatalf("http backend must not drive cvd through the launcher: %#v", config)
	}
}

func TestBackendValidation(t *testing.T) {
	for _, params := range []map[string]any{
		{"backend": "grpc"}, {"backend": 1}, {"backend": ""},
		{"cvd_user": "root"}, {"backend": "http", "cvd_user": "root"}, {"backend": "http", "cvd_user": "httpcvd"},
		{"backend": "exec", "cvd_user": ""}, {"backend": "exec", "cvd_user": "Bad User"}, {"backend": "exec", "cvd_user": 101},
		{"backend": "exec", "cvd_user": "root"},
		{"runtime_launcher": "true"}, {"runtime_launcher": 1}, {"backend": "exec", "runtime_launcher": false},
	} {
		params["fetch_images"] = true
		params["runtime_privileged"] = true
		params["service_account_name"] = "cuttlefish-runtime"
		if _, err := New("dev").RenderPod(context.Background(), testExporterSet(), &virtualtargetv1alpha1.VirtualTargetClass{}, params, nil, nil); err == nil {
			t.Errorf("accepted %v", params)
		}
	}
}

func TestEnrichExporterExportBackends(t *testing.T) {
	driver := virtualtargetv1alpha1.DriverConfig{Name: "cuttlefish", Type: cuttlefishDriverType}
	enrich := func(d virtualtargetv1alpha1.DriverConfig, params map[string]any) (map[string]any, error) {
		result, err := enrichExporterExportForTest([]virtualtargetv1alpha1.DriverConfig{d}, params)
		if err != nil {
			return nil, err
		}
		return configFor(t, result[0]), nil
	}

	config, err := enrich(driver, map[string]any{"backend": "exec"})
	if err != nil {
		t.Fatal(err)
	}
	if config["launcher_socket"] != launcherSocketPath || config["cvd_user"] != defaultCvdUser || config["managed"] != true {
		t.Fatalf("exec backend config = %#v", config)
	}
	if config["host"] != "127.0.0.1" || config["scheme"] != "http" {
		t.Fatalf("exec backend must keep the in-Pod endpoint for WebRTC: %#v", config)
	}
	config, err = enrich(driver, map[string]any{"backend": "exec", "cvd_user": "cvduser"})
	if err != nil || config["cvd_user"] != "cvduser" {
		t.Fatalf("cvd_user override not applied: %v %v", config["cvd_user"], err)
	}
	config, err = enrich(driver, nil)
	if err != nil {
		t.Fatal(err)
	}
	if _, exists := config["launcher_socket"]; exists {
		t.Fatal("http backend must not inject launcher_socket")
	}

	preset := virtualtargetv1alpha1.DriverConfig{Name: "cuttlefish", Type: cuttlefishDriverType, Config: mustJSON(map[string]any{"launcher_socket": "/tmp/x.sock"})}
	if _, err := enrich(preset, nil); err == nil {
		t.Fatal("template-provided launcher_socket must be rejected outside the exec backend")
	}
	config, err = enrich(preset, map[string]any{"backend": "exec"})
	if err != nil || config["launcher_socket"] != launcherSocketPath {
		t.Fatalf("exec backend must force the provisioner's launcher socket: %v %v", config["launcher_socket"], err)
	}
}

func TestRenderPod_webrtcDisabledByDefault(t *testing.T) {
	pod := renderTestPod(t, map[string]any{"fetch_images": true})
	for _, container := range pod.Spec.InitContainers {
		if container.Name == turnContainerName {
			t.Fatal("TURN relay must be opt-in")
		}
		if container.Name == runtimeContainerName && strings.Contains(container.Command[2], webrtcNginxPath) {
			t.Fatal("display vhost must be opt-in")
		}
	}
	result, err := enrichExporterExportForTest(
		[]virtualtargetv1alpha1.DriverConfig{{Name: "cuttlefish", Type: cuttlefishDriverType}}, nil)
	if err != nil {
		t.Fatal(err)
	}
	config := configFor(t, result[0])
	if _, exists := config["turn_port"]; exists {
		t.Fatal("driver must not advertise a display that does not exist")
	}
}

func TestRenderPod_webrtcTurn(t *testing.T) {
	pod := renderTestPod(t, map[string]any{"fetch_images": true, "webrtc_turn": true})
	indexes := map[string]int{}
	for i, container := range pod.Spec.InitContainers {
		indexes[container.Name] = i
	}
	if indexes[runtimeContainerName] >= indexes[turnContainerName] || indexes[turnContainerName] >= indexes[gateContainerName] {
		t.Fatalf("native sidecars must start before the readiness gate: %#v", indexes)
	}
	turn := initContainer(t, pod, turnContainerName)
	if turn.Image != DefaultTurnImage || turn.RestartPolicy == nil {
		t.Fatalf("TURN relay must run as a pinned sidecar: %#v", turn)
	}
	command := strings.Join(turn.Command, " ")
	if !strings.Contains(command, `cp "$(command -v turnserver)" /tmp/jumpstarter-turnserver`) ||
		!strings.Contains(command, `exec /tmp/jumpstarter-turnserver "$@"`) {
		t.Fatal("TURN must strip the image binary's file capabilities before executing without caps")
	}
	// TCP accepts only the forwarded loopback connection; UDP relays to the
	// streamer's host candidate on this Pod's own IP.
	for _, required := range []string{
		"--listening-ip=127.0.0.1",
		"--relay-ip=$(POD_IP)",
		fmt.Sprintf("--listening-port=%d", turnPortDefault),
		fmt.Sprintf("--user=%s:%s", turnUser, turnCredential),
		"--lt-cred-mech",
		"--no-udp",
		"--no-tcp-relay",
		"--cli-password=" + turnCredential,
		"--allow-loopback-peers",
		"--denied-peer-ip=0.0.0.0-255.255.255.255",
		"--denied-peer-ip=::-ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff",
		"--allowed-peer-ip=127.0.0.1",
		"--allowed-peer-ip=$(POD_IP)",
	} {
		if !strings.Contains(command, required) {
			t.Fatalf("TURN relay missing %q: %q", required, command)
		}
	}
	if len(turn.Env) != 1 || turn.Env[0].Name != "POD_IP" || turn.Env[0].ValueFrom == nil ||
		turn.Env[0].ValueFrom.FieldRef == nil || turn.Env[0].ValueFrom.FieldRef.FieldPath != "status.podIP" {
		t.Fatalf("TURN relay must bind the current Pod IP: %#v", turn.Env)
	}
	// The streamer gathers 15550-15599; a relay allocation landing there would
	// collide with the very media it relays.
	if turnRelayMin <= 15599 && turnRelayMax >= 15550 {
		t.Fatalf("relay range %d-%d overlaps the streamer's UDP candidates", turnRelayMin, turnRelayMax)
	}

	script := initContainer(t, pod, runtimeContainerName).Command[2]
	if !strings.Contains(script, "cat > "+webrtcNginxPath) {
		t.Fatalf("display vhost must be written into the runtime container: %q", script)
	}
	if strings.Index(script, webrtcNginxPath) > strings.Index(script, "run_services.sh") {
		t.Fatal("vhost must exist before nginx starts")
	}
	if !strings.Contains(script, fmt.Sprintf("turn:127.0.0.1:%d?transport=tcp", turnPortDefault)) {
		t.Fatalf("/infra_config must advertise the Pod-local relay: %q", script)
	}
	if strings.Contains(script, "stun:") {
		t.Fatal("public STUN must not survive the override")
	}
	if !strings.Contains(script, fmt.Sprintf("proxy_pass http://127.0.0.1:%d;", hostOrchestratorPort)) {
		t.Fatalf("vhost must proxy Host Orchestrator: %q", script)
	}
	// Loopback only, like the relay, so the lease stays the sole way in.
	if !strings.Contains(script, fmt.Sprintf("listen 127.0.0.1:%d;", webUIPortDefault)) || strings.Contains(script, "[::]") {
		t.Fatalf("display vhost must bind loopback only: %q", script)
	}
	for _, required := range []string{
		"$host !~ ^(127\\.0\\.0\\.1|localhost)$",
		"$http_sec_fetch_site ~* ^(cross-site|same-site)$",
		"$http_origin = \"http://$http_host\"",
		"$origin_ok = 0",
	} {
		if !strings.Contains(script, required) {
			t.Fatalf("display vhost lacks browser request check %q: %q", required, script)
		}
	}
	// The stock vhost answers the signalling WebSocket with 400 and the client
	// falls back to polling; ours upgrades it.
	if !strings.Contains(script, "(adb|connect)$") || !strings.Contains(script, `proxy_set_header Connection "Upgrade"`) {
		t.Fatalf("signalling WebSocket must be upgraded: %q", script)
	}
}

func TestEnrichExporterExport_webrtcPorts(t *testing.T) {
	parameters := map[string]any{"webrtc_turn": true}
	result, err := enrichExporterExportForTest(
		[]virtualtargetv1alpha1.DriverConfig{{Name: "cuttlefish", Type: cuttlefishDriverType}}, parameters)
	if err != nil {
		t.Fatal(err)
	}
	config := configFor(t, result[0])
	if config["turn_port"] != float64(turnPortDefault) || config["webui_port"] != float64(webUIPortDefault) {
		t.Fatalf("driver must learn the display ports: %#v", config)
	}
	ports, ok := config["health_ports"].([]any)
	if !ok || !slices.Contains(ports, any(float64(turnPortDefault))) || !slices.Contains(ports, any(float64(webUIPortDefault))) {
		t.Fatalf("a dead relay or vhost must fail the health probe: %#v", config["health_ports"])
	}

	preset := virtualtargetv1alpha1.DriverConfig{
		Name: "cuttlefish", Type: cuttlefishDriverType,
		Config: mustJSON(map[string]any{"turn_port": 1234}),
	}
	if _, err := enrichExporterExportForTest([]virtualtargetv1alpha1.DriverConfig{preset}, parameters); err == nil {
		t.Fatal("template-provided display ports must be rejected")
	}
}

func TestWebRTCValidation(t *testing.T) {
	for _, key := range []string{"turn_port", "webui_port"} {
		for _, port := range []int{15550, 15560, 15561, 15599} {
			if _, err := resolveWebRTCConfig(map[string]any{"webrtc_turn": true, key: port}); err == nil {
				t.Errorf("%s=%d overlaps streamer candidates", key, port)
			}
		}
		for _, port := range []int{15549, 15600} {
			if _, err := resolveWebRTCConfig(map[string]any{"webrtc_turn": true, key: port}); err != nil {
				t.Errorf("%s=%d outside streamer range: %v", key, port, err)
			}
		}
	}
	for name, parameters := range map[string]map[string]any{
		"host orchestrator": {"webrtc_turn": true, "webui_port": hostOrchestratorPort},
		"image vhost":       {"webrtc_turn": true, "webui_port": 2080},
		"netsim":            {"webrtc_turn": true, "turn_port": netsimPort},
		"hci":               {"webrtc_turn": true, "turn_port": hciPort},
		"identical ports":   {"webrtc_turn": true, "turn_port": webUIPortDefault},
		"operator port":     {"webrtc_turn": true, "webui_port": 1080},
		"relay range":       {"webrtc_turn": true, "turn_port": turnRelayMin},
		"privileged port":   {"webrtc_turn": true, "turn_port": 1023},
		"out of range":      {"webrtc_turn": true, "turn_port": 70000},
	} {
		if _, err := resolveWebRTCConfig(parameters); err == nil {
			t.Fatalf("%s must be rejected", name)
		}
	}
	if config, err := resolveWebRTCConfig(nil); err != nil || config.enabled {
		t.Fatalf("display must default off: %+v %v", config, err)
	}
	if _, err := resolveWebRTCConfig(map[string]any{"webrtc_turn": "true"}); err == nil {
		t.Fatal("webrtc_turn must reject non-boolean values")
	}
}

func TestRenderPod_execWebRTC(t *testing.T) {
	parameters := map[string]any{"backend": "exec", "webrtc_turn": true, "fetch_images": true}
	pod := renderTestPod(t, parameters)
	script := initContainer(t, pod, runtimeContainerName).Command[2]
	for _, required := range []string{
		"proxy_pass http://127.0.0.1:1080;",
		"listen 127.0.0.1:2090;",
		"http { include " + webrtcNginxPath + "; }",
		"nginx -c /tmp/jumpstarter-nginx.conf",
		"service cuttlefish-operator start",
		"exec runuser -u httpcvd -- /shared/jumpstarter-exec serve",
	} {
		if !strings.Contains(script, required) {
			t.Fatalf("exec display missing %q: %s", required, script)
		}
	}
	for _, forbidden := range []string{"run_services.sh", "service nginx start", "host_orchestrator", "sites-enabled/*"} {
		if strings.Contains(script, forbidden) {
			t.Fatalf("exec display must not start public control listeners: %s", script)
		}
	}
	initContainer(t, pod, turnContainerName)
	result, err := enrichExporterExportForTest(
		[]virtualtargetv1alpha1.DriverConfig{{Name: "cuttlefish", Type: cuttlefishDriverType}}, parameters)
	if err != nil {
		t.Fatal(err)
	}
	config := configFor(t, result[0])
	if config["launcher_socket"] != launcherSocketPath || config["turn_port"] != float64(turnPortDefault) || config["webui_port"] != float64(webUIPortDefault) {
		t.Fatalf("exec display configuration: %#v", config)
	}
}

func TestTurnSecurityAndResources(t *testing.T) {
	pod := renderTestPod(t, map[string]any{"fetch_images": true, "webrtc_turn": true})
	turn := initContainer(t, pod, turnContainerName)
	sc := turn.SecurityContext
	if sc == nil || sc.RunAsUser == nil || *sc.RunAsUser == 0 ||
		sc.RunAsNonRoot == nil || !*sc.RunAsNonRoot ||
		sc.AllowPrivilegeEscalation == nil || *sc.AllowPrivilegeEscalation ||
		sc.Capabilities == nil || !slices.Contains(sc.Capabilities.Drop, corev1.Capability("ALL")) {
		t.Fatalf("TURN relay must run without root privileges or capabilities: %#v", sc)
	}
	for _, name := range []corev1.ResourceName{corev1.ResourceCPU, corev1.ResourceMemory} {
		request, limit := turn.Resources.Requests[name], turn.Resources.Limits[name]
		if request.Sign() <= 0 || limit.Sign() <= 0 || request.Cmp(limit) > 0 {
			t.Fatalf("TURN must have a bounded %s budget: %#v", name, turn.Resources)
		}
	}
}

func TestTurnImageOverride(t *testing.T) {
	es := testExporterSet()
	vtc := &virtualtargetv1alpha1.VirtualTargetClass{}
	override := &virtualtargetv1alpha1.ImageOverrides{
		Turn: &virtualtargetv1alpha1.ImageSpec{Image: "registry.example.com/coturn:custom", ImagePullPolicy: corev1.PullAlways},
	}
	pod, err := New("dev").RenderPod(context.Background(), es, vtc, map[string]any{
		"fetch_images": true, "webrtc_turn": true, "runtime_privileged": true, "service_account_name": "cuttlefish-runtime",
	}, override, nil)
	if err != nil {
		t.Fatal(err)
	}
	turn := initContainer(t, pod, turnContainerName)
	if turn.Image != override.Turn.Image || turn.ImagePullPolicy != corev1.PullAlways {
		t.Fatalf("TURN image override was lost: %#v", turn)
	}
}
