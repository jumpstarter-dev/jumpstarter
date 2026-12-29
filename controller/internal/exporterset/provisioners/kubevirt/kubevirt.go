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

// Package kubevirt implements the kubevirt.jumpstarter.dev provisioner
// for ExporterSets. It creates VirtualMachine CRs on a remote KubeVirt
// cluster and lightweight exporter-only Pods on the management cluster.
package kubevirt

import (
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"strings"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	virtualtargetv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/virtualtarget/v1alpha1"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/exporterset"
	corev1 "k8s.io/api/core/v1"
	apiextensionsv1 "k8s.io/apiextensions-apiserver/pkg/apis/apiextensions/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/util/intstr"
	kubevirtv1 "kubevirt.io/api/core/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

const (
	ProvisionerName = "kubevirt.jumpstarter.dev"

	DefaultExporterImage = "quay.io/jumpstarter-dev/jumpstarter:latest"

	labelManagedBy  = "app.kubernetes.io/managed-by"
	labelExporter   = "jumpstarter.dev/exporter"
	labelProvenance = "jumpstarter.dev/provisioner"

	// annotationNamespace records where the exporter's VM was created, because the
	// namespace parameter can change while the VM exists.
	annotationNamespace = "kubevirt.jumpstarter.dev/namespace"

	credentialsVolumeName = "kubevirt-credentials"
	credentialsMountPath  = "/etc/jumpstarter/kubevirt"
	kubeconfigFilename    = "kubeconfig"

	kubevirtDriverType  = "jumpstarter_driver_kubevirt.driver.Kubevirt"
	kubevirtPowerType   = "jumpstarter_driver_kubevirt.driver.KubevirtPower"
	kubevirtConsoleType = "jumpstarter_driver_kubevirt.driver.KubevirtConsole"
	kubevirtStorageType = "jumpstarter_driver_kubevirt.driver.KubevirtStorage"
	tcpDriverType       = "jumpstarter_driver_network.driver.TcpNetwork"
)

// Provisioner implements the kubevirt.jumpstarter.dev provisioner.
type Provisioner struct {
	Version       string
	Client        client.Client
	remoteClients *remoteClientCache
}

// New creates a new KubeVirt provisioner.
func New(version string, c client.Client) *Provisioner {
	return &Provisioner{
		Version:       version,
		Client:        c,
		remoteClients: newRemoteClientCache(),
	}
}

func (p *Provisioner) Name() string {
	return ProvisionerName
}

func (p *Provisioner) resolveImage(image string) string {
	if p.Version == "" || p.Version == "dev" || strings.Contains(p.Version, "-g") {
		return image
	}
	version := strings.TrimPrefix(p.Version, "v")
	if base, ok := strings.CutSuffix(image, ":latest"); ok {
		return base + ":" + version
	}
	return image
}

func (p *Provisioner) resolveImageSpec(spec *virtualtargetv1alpha1.ImageSpec, defaultImage string) (string, corev1.PullPolicy) {
	image := p.resolveImage(defaultImage)
	pullPolicy := corev1.PullIfNotPresent

	if spec != nil {
		if spec.Image != "" {
			image = spec.Image
		}
		if spec.ImagePullPolicy != "" {
			pullPolicy = spec.ImagePullPolicy
		}
	}

	return image, pullPolicy
}

// ValidateParameters implements exporterset.ParameterValidator.
func (p *Provisioner) ValidateParameters(mergedParameters map[string]any) error {
	_, err := parseParams(mergedParameters)
	return err
}

// RenderPod creates a VirtualMachine on the remote KubeVirt cluster and
// returns a lightweight exporter-only Pod for the management cluster.
func (p *Provisioner) RenderPod(
	ctx context.Context,
	exporterSet *virtualtargetv1alpha1.ExporterSet,
	vtc *virtualtargetv1alpha1.VirtualTargetClass,
	mergedParameters map[string]any,
	images *virtualtargetv1alpha1.ImageOverrides,
	exporter *jumpstarterdevv1alpha1.Exporter,
) (*corev1.Pod, error) {
	params, err := parseParams(mergedParameters)
	if err != nil {
		return nil, fmt.Errorf("parse kubevirt parameters: %w", err)
	}
	params.Namespace = vmNamespace(exporter, params.Namespace)

	remoteClient, err := p.getRemoteClient(ctx, vtc)
	if err != nil {
		return nil, fmt.Errorf("get remote client: %w", err)
	}

	vm, err := p.buildVirtualMachine(exporter, params)
	if err != nil {
		return nil, fmt.Errorf("build VirtualMachine: %w", err)
	}

	if err := remoteClient.Create(ctx, vm); err != nil {
		if !apierrors.IsAlreadyExists(err) {
			return nil, fmt.Errorf("create VirtualMachine %s/%s on remote cluster: %w",
				vm.Namespace, vm.Name, err)
		}
		existing := &kubevirtv1.VirtualMachine{}
		if err := remoteClient.Get(ctx, client.ObjectKeyFromObject(vm), existing); err != nil {
			return nil, fmt.Errorf("get existing VirtualMachine %s/%s: %w",
				vm.Namespace, vm.Name, err)
		}
		if existing.Labels[labelManagedBy] != "jumpstarter" ||
			existing.Labels[labelProvenance] != ProvisionerName ||
			existing.Labels[labelExporter] != exporter.Name {
			return nil, fmt.Errorf(
				"VirtualMachine %s/%s already exists but is not managed by this provisioner "+
					"(labels: managed-by=%q, provisioner=%q, exporter=%q)",
				vm.Namespace, vm.Name,
				existing.Labels[labelManagedBy],
				existing.Labels[labelProvenance],
				existing.Labels[labelExporter],
			)
		}
		vm = existing
	}
	// Only once the VM exists, so that a rejected namespace can still be corrected.
	if err := p.recordNamespace(ctx, exporter, params.Namespace); err != nil {
		return nil, fmt.Errorf("record VM namespace on Exporter %s: %w", exporter.Name, err)
	}

	if err := ensureDisks(ctx, remoteClient, vm, params); err != nil {
		return nil, fmt.Errorf("create VM disks: %w", err)
	}

	if err := p.createServices(ctx, remoteClient, vm, params, exporter); err != nil {
		return nil, fmt.Errorf("create services: %w", err)
	}

	pod := p.buildExporterPod(exporterSet, vtc, images, exporter)

	if vtc.Spec.Scheduling != nil {
		if vtc.Spec.Scheduling.NodeSelector != nil {
			pod.Spec.NodeSelector = maps.Clone(vtc.Spec.Scheduling.NodeSelector)
		}
		if vtc.Spec.Scheduling.Tolerations != nil {
			pod.Spec.Tolerations = append([]corev1.Toleration(nil), vtc.Spec.Scheduling.Tolerations...)
		}
	}

	return pod, nil
}

// vmNamespace returns the recorded namespace of the exporter's VM, or the
// configured one if none is recorded yet.
func vmNamespace(exporter *jumpstarterdevv1alpha1.Exporter, configured string) string {
	if recorded := exporter.Annotations[annotationNamespace]; recorded != "" {
		return recorded
	}
	return configured
}

func (p *Provisioner) recordNamespace(
	ctx context.Context,
	exporter *jumpstarterdevv1alpha1.Exporter,
	namespace string,
) error {
	patch := client.MergeFrom(exporter.DeepCopy())
	metav1.SetMetaDataAnnotation(&exporter.ObjectMeta, annotationNamespace, namespace)
	return p.Client.Patch(ctx, exporter, patch)
}

// buildVirtualMachine constructs a KubeVirt VirtualMachine CR.
// Created with RunStrategy Halted - the Python driver's power.on() starts it.
func (p *Provisioner) buildVirtualMachine(
	exporter *jumpstarterdevv1alpha1.Exporter,
	params *KubevirtParams,
) (*kubevirtv1.VirtualMachine, error) {
	runStrategy := kubevirtv1.RunStrategyHalted

	memory, err := resource.ParseQuantity(params.Memory)
	if err != nil {
		return nil, fmt.Errorf("parse memory %q: %w", params.Memory, err)
	}

	vm := &kubevirtv1.VirtualMachine{
		ObjectMeta: metav1.ObjectMeta{
			Name:      exporter.Name,
			Namespace: params.Namespace,
			Labels: map[string]string{
				labelManagedBy:  "jumpstarter",
				labelExporter:   exporter.Name,
				labelProvenance: ProvisionerName,
			},
		},
		Spec: kubevirtv1.VirtualMachineSpec{
			RunStrategy: &runStrategy,
			Template: &kubevirtv1.VirtualMachineInstanceTemplateSpec{
				Spec: kubevirtv1.VirtualMachineInstanceSpec{
					Domain: kubevirtv1.DomainSpec{
						CPU: &kubevirtv1.CPU{
							Cores: uint32(params.CPU), // #nosec G115 -- validated 1..MaxUint32 by parseParams
						},
						Memory: &kubevirtv1.Memory{
							Guest: &memory,
						},
						Devices: kubevirtv1.Devices{
							Interfaces: []kubevirtv1.Interface{
								{
									Name: "default",
									InterfaceBindingMethod: kubevirtv1.InterfaceBindingMethod{
										Masquerade: &kubevirtv1.InterfaceMasquerade{},
									},
								},
							},
						},
					},
					Networks: []kubevirtv1.Network{
						{
							Name: "default",
							NetworkSource: kubevirtv1.NetworkSource{
								Pod: &kubevirtv1.PodNetwork{},
							},
						},
					},
					Volumes: []kubevirtv1.Volume{},
				},
			},
		},
	}

	configureDisks(vm, params)

	vmiSpec := &vm.Spec.Template.Spec
	iface := &vmiSpec.Domain.Devices.Interfaces[0]
	if params.SSHAccess != "" {
		iface.Ports = append(iface.Ports, kubevirtv1.Port{
			Name:     "ssh",
			Port:     22,
			Protocol: "TCP",
		})
	}
	for name, port := range params.ForwardPorts {
		iface.Ports = append(iface.Ports, kubevirtv1.Port{
			Name:     name,
			Port:     int32(port), // #nosec G115 -- validated 1..65535 by parseParams
			Protocol: "TCP",
		})
	}

	if params.CloudInit != "" {
		vmiSpec.Volumes = append(vmiSpec.Volumes, kubevirtv1.Volume{
			Name: "cloudinit",
			VolumeSource: kubevirtv1.VolumeSource{
				CloudInitNoCloud: &kubevirtv1.CloudInitNoCloudSource{
					UserData: params.CloudInit,
				},
			},
		})
		vmiSpec.Domain.Devices.Disks = append(vmiSpec.Domain.Devices.Disks, kubevirtv1.Disk{
			Name: "cloudinit",
			DiskDevice: kubevirtv1.DiskDevice{
				Disk: &kubevirtv1.DiskTarget{
					Bus: kubevirtv1.DiskBusVirtio,
				},
			},
		})
	}

	return vm, nil
}

// createServices creates Kubernetes Services on the remote cluster to expose
// SSH and forwardPorts. Services use ownerReferences to the VM for lifecycle
// management and are idempotent (AlreadyExists is ignored).
func (p *Provisioner) createServices(
	ctx context.Context,
	remoteClient client.Client,
	vm *kubevirtv1.VirtualMachine,
	params *KubevirtParams,
	exporter *jumpstarterdevv1alpha1.Exporter,
) error {
	if params.SSHAccess == "" && len(params.ForwardPorts) == 0 {
		return nil
	}

	svcType := corev1.ServiceTypeNodePort
	if params.SSHAccess == "LoadBalancer" {
		svcType = corev1.ServiceTypeLoadBalancer
	}

	ownerRef := metav1.OwnerReference{
		APIVersion: kubevirtv1.GroupVersion.String(),
		Kind:       "VirtualMachine",
		Name:       vm.Name,
		UID:        vm.UID,
	}

	if params.SSHAccess != "" {
		if err := p.createService(ctx, remoteClient, params.Namespace, ownerRef, exporter.Name,
			"ssh", svcType, 22000, 22); err != nil {
			return err
		}
	}

	for name, port := range params.ForwardPorts {
		if err := p.createService(ctx, remoteClient, params.Namespace, ownerRef, exporter.Name,
			name, svcType, int32(port), int32(port)); err != nil { // #nosec G115 -- validated 1..65535
			return err
		}
	}

	return nil
}

func (p *Provisioner) createService(
	ctx context.Context,
	remoteClient client.Client,
	namespace string,
	ownerRef metav1.OwnerReference,
	exporterName, portName string,
	svcType corev1.ServiceType,
	svcPort, targetPort int32,
) error {
	svc := &corev1.Service{
		ObjectMeta: metav1.ObjectMeta{
			Name:            exporterName + "-" + portName,
			Namespace:       namespace,
			OwnerReferences: []metav1.OwnerReference{ownerRef},
			Labels: map[string]string{
				labelManagedBy:  "jumpstarter",
				labelExporter:   exporterName,
				labelProvenance: ProvisionerName,
			},
		},
		Spec: corev1.ServiceSpec{
			Type: svcType,
			Selector: map[string]string{
				"vm.kubevirt.io/name": exporterName,
			},
			Ports: []corev1.ServicePort{
				{
					Name:       portName,
					Port:       svcPort,
					TargetPort: intstr.FromInt32(targetPort),
					Protocol:   corev1.ProtocolTCP,
				},
			},
		},
	}

	if err := remoteClient.Create(ctx, svc); err != nil {
		if !apierrors.IsAlreadyExists(err) {
			return fmt.Errorf("create Service %s/%s: %w", namespace, svc.Name, err)
		}
	}
	return nil
}

// buildExporterPod renders the management-cluster Pod for the exporter of a
// remote VM.
func (p *Provisioner) buildExporterPod(
	exporterSet *virtualtargetv1alpha1.ExporterSet,
	vtc *virtualtargetv1alpha1.VirtualTargetClass,
	images *virtualtargetv1alpha1.ImageOverrides,
	exporter *jumpstarterdevv1alpha1.Exporter,
) *corev1.Pod {
	// The exporter exits when its lease ends. Under ExitAndReplace that must
	// complete the Pod: a terminal Pod is what gets the VM replaced.
	restartPolicy := corev1.RestartPolicyNever
	if exporterSet.Spec.RecycleStrategy == virtualtargetv1alpha1.RecycleStrategyInPlaceReuse {
		restartPolicy = corev1.RestartPolicyAlways
	}

	var exporterSpec *virtualtargetv1alpha1.ImageSpec
	if images != nil {
		exporterSpec = images.Exporter
	}
	exporterImage, exporterPullPolicy := p.resolveImageSpec(exporterSpec, DefaultExporterImage)

	return &corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{
			Name:        exporter.Name,
			Namespace:   exporterSet.Namespace,
			Labels:      maps.Clone(exporterSet.Spec.Template.Metadata.Labels),
			Annotations: maps.Clone(exporterSet.Spec.Template.Metadata.Annotations),
		},
		Spec: corev1.PodSpec{
			RestartPolicy: restartPolicy,
			Containers: []corev1.Container{
				{
					Name:            "exporter",
					Image:           exporterImage,
					ImagePullPolicy: exporterPullPolicy,
					Command:         []string{"jmp", "run", "--exporter-config", exporterset.ExporterConfigMountPath + "/config.yaml"},
					VolumeMounts: []corev1.VolumeMount{
						{Name: credentialsVolumeName, MountPath: credentialsMountPath, ReadOnly: true},
					},
				},
			},
			Volumes: []corev1.Volume{
				{
					Name: credentialsVolumeName,
					VolumeSource: corev1.VolumeSource{
						Secret: &corev1.SecretVolumeSource{
							SecretName: vtc.Spec.CredentialsSecretRef.Name,
						},
					},
				},
			},
		},
	}
}

// EnrichExporterExport injects KubeVirt-specific driver configuration
// so the Python driver knows how to reach the remote VM.
func (p *Provisioner) EnrichExporterExport(
	ctx context.Context,
	vtc *virtualtargetv1alpha1.VirtualTargetClass,
	drivers []virtualtargetv1alpha1.DriverConfig,
	mergedParameters map[string]any,
	exporter *jumpstarterdevv1alpha1.Exporter,
) ([]virtualtargetv1alpha1.DriverConfig, error) {
	params, err := parseParams(mergedParameters)
	if err != nil {
		return nil, fmt.Errorf("parse kubevirt parameters: %w", err)
	}
	params.Namespace = vmNamespace(exporter, params.Namespace)

	vmName := exporter.Name

	result := make([]virtualtargetv1alpha1.DriverConfig, 0, len(drivers)+6)

	hasKubevirt := false
	for _, d := range drivers {
		if d.Type == kubevirtDriverType {
			hasKubevirt = true
		}
		result = append(result, d)
	}

	kubeconfigPath := credentialsMountPath + "/" + kubeconfigFilename

	if !hasKubevirt {
		baseCfg := map[string]any{
			"namespace":  params.Namespace,
			"vm_name":    vmName,
			"kubeconfig": kubeconfigPath,
		}

		result = append(result,
			virtualtargetv1alpha1.DriverConfig{Name: "power", Type: kubevirtPowerType, Config: mustJSON(baseCfg)},
			virtualtargetv1alpha1.DriverConfig{Name: "console", Type: kubevirtConsoleType, Config: mustJSON(baseCfg)},
		)

		// Flashing replaces DataVolume-backed disks, so the storage driver only
		// exists for them; a containerDisk VM has nothing it could target.
		if params.Storage.Type == StorageTypeDataVolume {
			storageCfg := maps.Clone(baseCfg)
			storageCfg["disks"] = diskDriverConfig(params)
			storageCfg["upload_proxy_url"] = params.Storage.UploadProxyURL
			storageCfg["upload_ca"] = params.Storage.UploadProxyCA

			result = append(result, virtualtargetv1alpha1.DriverConfig{
				Name: "storage", Type: kubevirtStorageType, Config: mustJSON(storageCfg),
			})
		}

		if params.SSHAccess != "" {
			sshHost, sshPort, err := p.resolveServiceAddress(ctx, vtc, params, exporter.Name+"-ssh", 22000)
			if err != nil {
				return nil, fmt.Errorf("resolve SSH service address: %w", err)
			}
			if sshHost != "" {
				result = append(result, virtualtargetv1alpha1.DriverConfig{
					Name: "ssh",
					Type: tcpDriverType,
					Config: mustJSON(map[string]any{
						"host": sshHost,
						"port": sshPort,
					}),
				})
			}
		}

		for name, port := range params.ForwardPorts {
			if findDriverByName(drivers, name) != nil {
				continue
			}
			host, resolvedPort, err := p.resolveServiceAddress(ctx, vtc, params, exporter.Name+"-"+name, int32(port))
			if err != nil {
				return nil, fmt.Errorf("resolve forwarded port %q service address: %w", name, err)
			}
			if host != "" {
				result = append(result, virtualtargetv1alpha1.DriverConfig{
					Name:   name,
					Type:   tcpDriverType,
					Config: mustJSON(map[string]any{"host": host, "port": resolvedPort}),
				})
			}
		}
	}

	return result, nil
}

// resolveServiceAddress fetches a Service from the remote cluster and returns
// an address reachable from the management cluster.
func (p *Provisioner) resolveServiceAddress(
	ctx context.Context,
	vtc *virtualtargetv1alpha1.VirtualTargetClass,
	params *KubevirtParams,
	svcName string,
	defaultPort int32,
) (string, int32, error) {
	if vtc == nil {
		return "", 0, nil
	}

	remoteClient, err := p.getRemoteClient(ctx, vtc)
	if err != nil {
		return "", 0, err
	}

	svc := &corev1.Service{}
	key := client.ObjectKey{Name: svcName, Namespace: params.Namespace}
	if err := remoteClient.Get(ctx, key, svc); err != nil {
		return "", 0, err
	}

	port := defaultPort
	if len(svc.Spec.Ports) > 0 {
		if svc.Spec.Type == corev1.ServiceTypeNodePort && svc.Spec.Ports[0].NodePort > 0 {
			port = svc.Spec.Ports[0].NodePort
		} else {
			port = svc.Spec.Ports[0].Port
		}
	}

	if svc.Spec.Type == corev1.ServiceTypeLoadBalancer {
		for _, ing := range svc.Status.LoadBalancer.Ingress {
			if ing.IP != "" {
				return ing.IP, port, nil
			}
			if ing.Hostname != "" {
				return ing.Hostname, port, nil
			}
		}
		return "", 0, fmt.Errorf("LoadBalancer service %s/%s has no ingress address", params.Namespace, svcName)
	}

	if svc.Spec.Type == corev1.ServiceTypeNodePort {
		host, err := resolveNodeAddress(ctx, remoteClient)
		if err != nil {
			return "", 0, err
		}
		return host, port, nil
	}

	if svc.Spec.ClusterIP != "" && svc.Spec.ClusterIP != "None" {
		return svc.Spec.ClusterIP, port, nil
	}

	return "", 0, fmt.Errorf("service %s/%s has no reachable address", params.Namespace, svcName)
}

func resolveNodeAddress(ctx context.Context, remoteClient client.Client) (string, error) {
	nodes := &corev1.NodeList{}
	if err := remoteClient.List(ctx, nodes); err != nil {
		return "", fmt.Errorf("list nodes for NodePort service: %w", err)
	}
	for _, addressType := range []corev1.NodeAddressType{corev1.NodeExternalIP, corev1.NodeInternalIP} {
		for _, node := range nodes.Items {
			for _, address := range node.Status.Addresses {
				if address.Type == addressType && address.Address != "" {
					return address.Address, nil
				}
			}
		}
	}
	return "", fmt.Errorf("no node address available for NodePort service")
}

// Cleanup deletes the exporter's VirtualMachine from the remote cluster, which
// garbage-collects the Services and DataVolumes it owns.
func (p *Provisioner) Cleanup(
	ctx context.Context,
	exporterSet *virtualtargetv1alpha1.ExporterSet,
	exporter *jumpstarterdevv1alpha1.Exporter,
) error {
	vtc, err := p.classForCleanup(ctx, exporterSet)
	if err != nil {
		return err
	}
	if vtc.Spec.ReclaimPolicy == virtualtargetv1alpha1.ReclaimPolicyRetain {
		return nil
	}

	namespace := exporter.Annotations[annotationNamespace]
	if namespace == "" { // no VM yet, or one from before namespaces were recorded
		params, err := exporterset.MergeParameters(vtc.Spec.Parameters, exporterSet.Spec.Parameters)
		if err != nil {
			return fmt.Errorf("merge parameters for cleanup: %w", err)
		}
		// Only the namespace: an error in another parameter must not keep the VM.
		namespace, _ = params["namespace"].(string)
		if namespace == "" {
			return nil // a VM cannot be created without one
		}
	}

	remoteClient, err := p.getRemoteClient(ctx, vtc)
	if apierrors.IsNotFound(err) && !exporterSet.DeletionTimestamp.IsZero() {
		// Retrying without the Secret would only block the deletion.
		return &exporterset.OrphanedResourcesError{Message: fmt.Sprintf(
			"VirtualMachine %s/%s and the Services and disks it owns may remain on the target cluster: %v",
			namespace, exporter.Name, err)}
	}
	if err != nil {
		return fmt.Errorf("get remote client for cleanup: %w", err)
	}

	vm := &kubevirtv1.VirtualMachine{ObjectMeta: metav1.ObjectMeta{Name: exporter.Name, Namespace: namespace}}
	if err := remoteClient.Delete(ctx, vm); client.IgnoreNotFound(err) != nil {
		return fmt.Errorf("delete VirtualMachine %s/%s: %w", namespace, exporter.Name, err)
	}
	return nil
}

// ClassRecord returns the part of the class that Cleanup reads, as a class spec.
// Other parameters are left out: cloud-init can hold credentials.
func (p *Provisioner) ClassRecord(vtc *virtualtargetv1alpha1.VirtualTargetClass) (string, error) {
	params, err := exporterset.MergeParameters(vtc.Spec.Parameters, nil)
	if err != nil {
		return "", err
	}
	record, err := json.Marshal(virtualtargetv1alpha1.VirtualTargetClassSpec{
		Provisioner:          vtc.Spec.Provisioner,
		CredentialsSecretRef: vtc.Spec.CredentialsSecretRef,
		ReclaimPolicy:        vtc.Spec.ReclaimPolicy,
		Parameters:           mustJSON(map[string]any{"namespace": params["namespace"]}),
	})
	return string(record), err
}

// classForCleanup returns the set's class, or its record once it is deleted.
func (p *Provisioner) classForCleanup(
	ctx context.Context,
	exporterSet *virtualtargetv1alpha1.ExporterSet,
) (*virtualtargetv1alpha1.VirtualTargetClass, error) {
	key := client.ObjectKey{Namespace: exporterSet.Namespace, Name: exporterSet.Spec.VirtualTargetClassName}
	vtc := &virtualtargetv1alpha1.VirtualTargetClass{}
	err := p.Client.Get(ctx, key, vtc)
	record, recorded := exporterSet.Annotations[exporterset.AnnotationClassRecord]
	if apierrors.IsNotFound(err) && recorded {
		vtc = &virtualtargetv1alpha1.VirtualTargetClass{ObjectMeta: metav1.ObjectMeta{Namespace: key.Namespace, Name: key.Name}}
		err = json.Unmarshal([]byte(record), &vtc.Spec)
	}
	if err != nil {
		return nil, fmt.Errorf("read VirtualTargetClass %s: %w", key, err)
	}
	return vtc, nil
}

func findDriverByName(drivers []virtualtargetv1alpha1.DriverConfig, name string) *virtualtargetv1alpha1.DriverConfig {
	for i := range drivers {
		if drivers[i].Name == name {
			return &drivers[i]
		}
	}
	return nil
}

func mustJSON(v any) *apiextensionsv1.JSON {
	raw, _ := json.Marshal(v)
	return &apiextensionsv1.JSON{Raw: raw}
}
