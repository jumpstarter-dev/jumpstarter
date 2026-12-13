package v1alpha1

import (
	"fmt"
	"slices"
	"strings"
	"testing"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
)

func TestExporter_InternalSubject(t *testing.T) {
	t.Run("without annotations", func(t *testing.T) {
		e := &Exporter{
			ObjectMeta: metav1.ObjectMeta{
				Name:      "my-exporter",
				Namespace: "default",
				UID:       types.UID("123e4567-e89b-12d3-a456-426614174000"),
			},
		}
		expected := "exporter:default:my-exporter:123e4567-e89b-12d3-a456-426614174000"
		if got := e.InternalSubject(); got != expected {
			t.Errorf("got %v, want %v", got, expected)
		}
	})

	t.Run("with both migrated annotations", func(t *testing.T) {
		e := &Exporter{
			ObjectMeta: metav1.ObjectMeta{
				Name:      "my-exporter",
				Namespace: "default",
				UID:       types.UID("123e4567-e89b-12d3-a456-426614174000"),
				Annotations: map[string]string{
					AnnotationMigratedNamespace: "old-namespace",
					AnnotationMigratedUID:       "old-uid-value",
				},
			},
		}
		expected := "exporter:old-namespace:my-exporter:old-uid-value"
		if got := e.InternalSubject(); got != expected {
			t.Errorf("got %v, want %v", got, expected)
		}
	})

	t.Run("empty annotation values are ignored", func(t *testing.T) {
		e := &Exporter{
			ObjectMeta: metav1.ObjectMeta{
				Name:      "my-exporter",
				Namespace: "default",
				UID:       types.UID("123e4567-e89b-12d3-a456-426614174000"),
				Annotations: map[string]string{
					AnnotationMigratedNamespace: "",
					AnnotationMigratedUID:       "",
				},
			},
		}
		expected := "exporter:default:my-exporter:123e4567-e89b-12d3-a456-426614174000"
		if got := e.InternalSubject(); got != expected {
			t.Errorf("got %v, want %v", got, expected)
		}
	})
}

// TestValidateExporterEnabledForLease verifies the shared disabled-exporter rule.
func TestValidateExporterEnabledForLease(t *testing.T) {
	disabled := false

	tests := []struct {
		name          string
		exporter      *Exporter
		allowDisabled bool
		wantError     bool
	}{
		{
			name:      "nil exporter",
			exporter:  nil,
			wantError: false,
		},
		{
			name: "enabled exporter",
			exporter: &Exporter{
				ObjectMeta: metav1.ObjectMeta{Name: "enabled"},
			},
			wantError: false,
		},
		{
			name: "disabled exporter without override",
			exporter: &Exporter{
				ObjectMeta: metav1.ObjectMeta{Name: "disabled"},
				Spec:       ExporterSpec{Enabled: &disabled},
			},
			wantError: true,
		},
		{
			name: "disabled exporter with override",
			exporter: &Exporter{
				ObjectMeta: metav1.ObjectMeta{Name: "disabled"},
				Spec:       ExporterSpec{Enabled: &disabled},
			},
			allowDisabled: true,
			wantError:     false,
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			err := ValidateExporterEnabledForLease(tt.exporter, tt.allowDisabled)
			if (err != nil) != tt.wantError {
				t.Fatalf("ValidateExporterEnabledForLease() error = %v, wantError %v", err, tt.wantError)
			}
			if tt.wantError && !strings.Contains(err.Error(), "requested exporter disabled is disabled") {
				t.Fatalf("unexpected error: %v", err)
			}
		})
	}
}

func TestExporterListToProtobufEnabled(t *testing.T) {
	for _, enabled := range []struct {
		name  string
		value *bool
		want  bool
	}{
		{"enabled", new(true), true},
		{"disabled", new(false), false},
		{"omitted", nil, true},
	} {
		for _, online := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/online=%t", enabled.name, online), func(t *testing.T) {
				condition := metav1.ConditionFalse
				state := ExporterStatusOffline
				if online {
					condition = metav1.ConditionTrue
					state = ExporterStatusAvailable
				}
				exporters := ExporterList{Items: []Exporter{{
					ObjectMeta: metav1.ObjectMeta{Name: "test", Namespace: "default"},
					Spec:       ExporterSpec{Enabled: enabled.value},
					Status: ExporterStatus{
						ExporterStatusValue: state,
						Conditions:          []metav1.Condition{{Type: string(ExporterConditionTypeOnline), Status: condition}},
					},
				}}}
				response := exporters.ToProtobuf()
				if len(response.Exporters) != 1 {
					t.Fatalf("expected one exporter, got %d", len(response.Exporters))
				}
				got := response.Exporters[0]
				if got.Enabled == nil || got.GetEnabled() != enabled.want {
					t.Fatalf("enabled = %v, want present %t", got.Enabled, enabled.want)
				}
				if got.Status != stringToProtoStatus(state) {
					t.Fatalf("status = %v, want %s", got.Status, state)
				}
			})
		}
	}
}

func TestExporterToProtobufDrivers(t *testing.T) {
	device := func(uuid string, parent *string, name, client string) Device {
		labels := map[string]string{driverClientLabel: client}
		if name != "" {
			labels[driverNameLabel] = name
		}
		return Device{Uuid: uuid, ParentUuid: parent, Labels: labels}
	}
	root := device("r", nil, "", "jumpstarter_driver_composite.client.CompositeClient")

	type driver struct{ path, client string }
	tests := []struct {
		name    string
		devices []Device
		want    []driver
	}{
		{
			name: "each driver by its path from the root, the root left out",
			devices: []Device{
				root,
				device("d", new("r"), "dutlink", "jumpstarter_driver_dutlink.client.DutlinkClient"),
				device("p", new("d"), "power", "jumpstarter_driver_power.client.PowerClient"),
				device("s", new("r"), "ssh", "jumpstarter_driver_network.client.SSHClient"),
			},
			want: []driver{
				{"dutlink", "jumpstarter_driver_dutlink.client.DutlinkClient"},
				{"dutlink power", "jumpstarter_driver_power.client.PowerClient"},
				{"ssh", "jumpstarter_driver_network.client.SSHClient"},
			},
		},
		{
			// A Proxy reports its target again under its own name, and the
			// target's children again after it, with the same UUIDs.
			name: "a proxy's children are listed under the proxy too",
			devices: []Device{
				root,
				device("q", new("r"), "qemu", "jumpstarter_driver_qemu.client.QemuClient"),
				device("f", new("q"), "flasher", "jumpstarter_driver_opendal.client.FlasherClient"),
				device("c", new("f"), "storage", "jumpstarter_driver_opendal.client.StorageClient"),
				device("f", new("r"), "flasher", "jumpstarter_driver_opendal.client.FlasherClient"),
				device("c", new("f"), "storage", "jumpstarter_driver_opendal.client.StorageClient"),
			},
			want: []driver{
				{"qemu", "jumpstarter_driver_qemu.client.QemuClient"},
				{"qemu flasher", "jumpstarter_driver_opendal.client.FlasherClient"},
				{"qemu flasher storage", "jumpstarter_driver_opendal.client.StorageClient"},
				{"flasher", "jumpstarter_driver_opendal.client.FlasherClient"},
				{"flasher storage", "jumpstarter_driver_opendal.client.StorageClient"},
			},
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			exporter := Exporter{
				ObjectMeta: metav1.ObjectMeta{Name: "board", Namespace: "default"},
				Status:     ExporterStatus{Devices: tt.devices},
			}
			var got []driver
			for _, d := range exporter.ToProtobuf().GetDrivers() {
				got = append(got, driver{strings.Join(d.GetPath(), " "), d.GetClientClass()})
			}
			if !slices.Equal(got, tt.want) {
				t.Fatalf("drivers = %v, want %v", got, tt.want)
			}
		})
	}
}
