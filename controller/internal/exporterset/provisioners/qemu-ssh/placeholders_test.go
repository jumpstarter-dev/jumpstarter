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

package qemussh

import (
	"errors"
	"fmt"
	"net/netip"
	"reflect"
	"strings"
	"testing"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

func mustPlan(t *testing.T, cfg any, slot int) *instanceResources {
	t.Helper()
	res, err := planInstanceResources([]any{cfg}, slot, defaultHostRanges(), "/b/.s/abcd1234")
	if err != nil {
		t.Fatal(err)
	}
	return res
}

func mustResolve(t *testing.T, res *instanceResources, cfg any) any {
	t.Helper()
	out, err := res.resolve(cfg)
	if err != nil {
		t.Fatal(err)
	}
	return out
}

func TestPlaceholders_resolveKinds(t *testing.T) {
	cfg := map[string]any{
		"slot":      "${slot}",
		"ssh":       "${port:ssh}",
		"listen":    "127.0.0.1:${port:gnss}",
		"block":     "${port:radio:10}",
		"after":     "${port:serial}",
		"socket":    "${socket:wifi.sock}",
		"mcast":     "${mcast:lan}",
		"maddr":     "${mcast_addr:lan}",
		"mport":     "${mcast_port:lan}",
		"mac":       "${mac:lan}",
		"untouched": "${HOME}/x and ${notakind:y}",
		"list":      []any{"-netdev", "socket,id=x,listen=:${port:gnss}"},
	}
	res := mustPlan(t, cfg, 2)
	got := mustResolve(t, res, cfg).(map[string]any)

	// Slot 2 of the default ranges: ports from 22200 + 2*32 = 22264.
	// Layout: ssh first, then by name: gnss, mcast/lan, radio (10), serial.
	want := map[string]any{
		"slot":      2,
		"ssh":       22264,
		"listen":    "127.0.0.1:22265",
		"block":     22267,
		"after":     22277,
		"socket":    "/b/.s/abcd1234/wifi.sock",
		"mcast":     "239.255.0.66:22266",
		"maddr":     "239.255.0.66",
		"mport":     22266,
		"mac":       "02:4a:53:00:02:00",
		"untouched": "${HOME}/x and ${notakind:y}",
		"list":      []any{"-netdev", "socket,id=x,listen=:22265"},
	}
	if !reflect.DeepEqual(got, want) {
		t.Errorf("resolved\n got %#v\nwant %#v", got, want)
	}
}

func TestPlaceholders_instancesOnOneHostNeverShare(t *testing.T) {
	cfg := map[string]any{
		"a": "${port:a}", "b": "${port:b:4}", "m": "${mcast:lan}", "s": "${socket:x}", "mac": "${mac:lan}",
	}
	seen := map[string]int{}
	for slot := range 8 {
		got := mustResolve(t, mustPlan(t, cfg, slot), cfg).(map[string]any)
		for k, v := range got {
			if k == "s" {
				continue // socket paths differ by runtime directory, not by slot
			}
			key := k + "=" + fmt.Sprint(v)
			if prev, dup := seen[key]; dup {
				t.Fatalf("slots %d and %d share %s", prev, slot, key)
			}
			seen[key] = slot
		}
	}
	// Ports of different names within one block never overlap, widths included.
	got := mustResolve(t, mustPlan(t, cfg, 0), cfg).(map[string]any)
	a, b := got["a"].(int), got["b"].(int)
	if a >= b && a < b+4 {
		t.Fatalf("port a %d lies inside b's block %d..%d", a, b, b+3)
	}
}

func TestPlaceholders_sameAcrossDeploys(t *testing.T) {
	cfg := map[string]any{"z": "${port:z}", "a": "${port:a}", "ssh": "${port:ssh}"}
	first := mustResolve(t, mustPlan(t, cfg, 1), cfg)
	for range 20 {
		if again := mustResolve(t, mustPlan(t, cfg, 1), cfg); !reflect.DeepEqual(first, again) {
			t.Fatal("placeholder layout is not deterministic")
		}
	}
	if first.(map[string]any)["ssh"] != 22232 {
		t.Errorf("ssh is not first in the block: %v", first)
	}
}

func TestPlaceholders_errors(t *testing.T) {
	for name, cfg := range map[string]any{
		"no name":        "${port}",
		"slot with name": "${slot:x}",
		"width on mcast": "${mcast:lan:2}",
		"zero width":     "${port:x:0}",
		"widths differ":  []any{"${port:x:2}", "${port:x:3}"},
	} {
		if _, err := planInstanceResources([]any{cfg}, 0, defaultHostRanges(), "/b"); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}

	small := defaultHostRanges()
	small.PerInstance = 3
	if _, err := planInstanceResources([]any{[]any{"${port:a:2}", "${port:b:2}"}}, 0, small, "/b"); err == nil ||
		!strings.Contains(err.Error(), "perInstance") {
		t.Errorf("block overflow: %v", err)
	}

	long := "/" + strings.Repeat("d", 90)
	res, err := planInstanceResources([]any{"${socket:qmp-monitor.sock}"}, 0, defaultHostRanges(), long)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := res.resolve("${socket:qmp-monitor.sock}"); err == nil || !strings.Contains(err.Error(), "Unix socket") {
		t.Errorf("over-long socket path: %v", err)
	}
}

func TestHostRanges(t *testing.T) {
	r := defaultHostRanges()
	if err := r.slotFits(0); err != nil {
		t.Fatal(err)
	}
	// 22200 + 1354*32 - 1 = 65527; slot 1354 is the last that fits.
	if err := r.slotFits(1353); err != nil {
		t.Fatal(err)
	}
	if err := r.slotFits(1354); !errors.Is(err, ErrHostUnavailable) {
		t.Fatalf("slot past the port range: %v", err)
	}

	agent := &jumpstarterdevv1alpha1.HostAgent{ObjectMeta: metav1.ObjectMeta{Name: "h", Namespace: "n"}}
	agent.Spec.Ports = &jumpstarterdevv1alpha1.HostAgentPorts{Base: new(int32(30000)), PerInstance: new(int32(8))}
	agent.Spec.Multicast = &jumpstarterdevv1alpha1.HostAgentMulticast{Network: "239.1.2.0/24"}
	got, err := hostRangesFor(agent)
	if err != nil {
		t.Fatal(err)
	}
	if got.PortBase != 30000 || got.PerInstance != 8 || got.Multicast != netip.MustParsePrefix("239.1.2.0/24") {
		t.Errorf("ranges %+v", got)
	}
	// A /24 holds 256 groups: 32 slots of 8.
	if err := got.slotFits(31); err != nil {
		t.Fatal(err)
	}
	if err := got.slotFits(32); !errors.Is(err, ErrHostUnavailable) {
		t.Fatalf("slot past the multicast range: %v", err)
	}

	agent.Spec.Multicast.Network = "10.0.0.0/8"
	if _, err := hostRangesFor(agent); err == nil {
		t.Error("unicast range accepted for multicast")
	}
}

func TestCheckSharedNetwork(t *testing.T) {
	for name, cfg := range map[string]any{
		"fixed hostfwd": map[string]any{"hostfwd": map[string]any{"automation": map[string]any{"hostport": float64(8080)}}},
		"fixed listen":  map[string]any{"serial_ports": map[string]any{"gnss": map[string]any{"listen": "127.0.0.1:2947"}}},
		"fixed mcast": map[string]any{"backends": []any{
			map[string]any{"kind": "netdev", "type": "socket", "id": "lan", "mcast": "230.0.0.1:12345"},
		}},
		"fixed local.port": map[string]any{"backends": []any{map[string]any{"local.port": "5000"}}},
	} {
		if err := checkSharedNetwork("qemu", cfg); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
	for name, cfg := range map[string]any{
		"placeholders": map[string]any{
			"hostfwd": map[string]any{"automation": map[string]any{"hostport": "${port:automation}", "guestport": float64(8080)}},
			"backends": []any{
				map[string]any{"mcast": "${mcast:lan}"},
				map[string]any{"listen": "127.0.0.1:${port:wan}"},
			},
		},
		"unix listen": map[string]any{"listen": "unix:/b/.s/x/s.sock"},
		"guest ports": map[string]any{"hostfwd": map[string]any{"ssh": map[string]any{"guestport": float64(22)}}},
	} {
		if err := checkSharedNetwork("qemu", cfg); err != nil {
			t.Errorf("%s: %v", name, err)
		}
	}
}

func TestPinMulticastToLoopback(t *testing.T) {
	socket := map[string]any{"kind": "netdev", "type": "socket", "id": "lan", "mcast": "${mcast:lan}"}
	dgram := map[string]any{"type": "dgram", "remote.host": "${mcast_addr:lan}", "remote.port": "${mcast_port:lan}"}
	cfg := map[string]any{"backends": []any{socket, dgram}}
	if err := pinMulticastToLoopback("qemu", cfg); err != nil {
		t.Fatal(err)
	}
	if socket["localaddr"] != "127.0.0.1" || dgram["local.host"] != "127.0.0.1" {
		t.Errorf("not pinned: %v %v", socket, dgram)
	}

	if err := pinMulticastToLoopback("qemu", map[string]any{"mcast": "x", "localaddr": "0.0.0.0"}); err == nil {
		t.Error("a non-loopback localaddr was accepted")
	}
	if err := pinMulticastToLoopback("qemu", map[string]any{
		"extra_args": []any{"-netdev", "socket,id=x,mcast=${mcast:x}"},
	}); err == nil {
		t.Error("a raw mcast argument without localaddr was accepted")
	}
	if err := pinMulticastToLoopback("qemu", map[string]any{
		"extra_args": []any{"-netdev", "socket,id=x,mcast=${mcast:x},localaddr=127.0.0.1"},
	}); err != nil {
		t.Errorf("a pinned raw argument was refused: %v", err)
	}
}
