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
	"encoding/json"
	"fmt"
	"net/netip"
	"path"
	"regexp"
	"slices"
	"strconv"
	"strings"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	virtualtargetv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/virtualtarget/v1alpha1"
	apiextensionsv1 "k8s.io/apiextensions-apiserver/pkg/apis/apiextensions/v1"
)

// Per-instance placeholders (JEP-0021).
//
// Instances that share a host's network stack (the native flavours, or
// quadlets with host networking) collide on anything host-wide: TCP and UDP
// ports, multicast groups, Unix socket paths. A template marks every such
// value with a placeholder, and the provisioner resolves it per instance
// before writing exporter.yaml, across every driver's config, so a QEMU
// backend and the driver that connects to it agree on one value:
//
//	${slot}            the instance's slot on its host (a number)
//	${port:NAME}       a port from the slot's block on the HostAgent
//	${port:NAME:N}     the first of N consecutive ports, for programs that
//	                   derive ports from a base (port+1, port+9, …)
//	${socket:NAME}     a Unix socket path in the instance's runtime directory
//	${mcast:NAME}      "ADDR:PORT", a multicast group unique to this instance
//	${mcast_addr:NAME} its address, ${mcast_port:NAME} its port
//	${mac:NAME}        a locally administered MAC unique on this host
//
// A value that is exactly one numeric placeholder (slot, port, mcast_port)
// becomes a number; anything else is substituted as text. Other ${…} text
// is left alone. Templates without placeholders are unchanged.

var placeholderRE = regexp.MustCompile(
	`\$\{(slot|port|socket|mcast|mcast_addr|mcast_port|mac)(?::([A-Za-z0-9][A-Za-z0-9_.-]*))?(?::([0-9]+))?\}`)

const (
	defaultPortBase         = 22200
	defaultPortsPerInstance = 32
	defaultMulticastNet     = "239.255.0.0/16"

	// maxSunPath is the longest Unix socket path macOS accepts (104 bytes,
	// including the terminating NUL); Linux allows 107.
	maxSunPath = 103

	// qemuSocketOverhead is what the QEMU driver adds below TMPDIR for its
	// own sockets: "/tmpXXXXXXXX/serial.sock".
	qemuSocketOverhead = len("/tmpXXXXXXXX/serial.sock")

	// mcastPortName prefixes the port-block names multicast groups use, so
	// ${port:lan} and ${mcast:lan} never share a port.
	mcastPortName = "mcast/"
)

// hostRanges are a host's per-instance port and multicast ranges.
type hostRanges struct {
	PortBase    int
	PerInstance int
	Multicast   netip.Prefix
}

func defaultHostRanges() hostRanges {
	return hostRanges{
		PortBase:    defaultPortBase,
		PerInstance: defaultPortsPerInstance,
		Multicast:   netip.MustParsePrefix(defaultMulticastNet),
	}
}

// hostRangesFor reads and defaults a HostAgent's ranges.
func hostRangesFor(agent *jumpstarterdevv1alpha1.HostAgent) (hostRanges, error) {
	r := defaultHostRanges()
	if agent == nil {
		return r, nil
	}
	if p := agent.Spec.Ports; p != nil {
		if p.Base != nil {
			r.PortBase = int(*p.Base)
		}
		if p.PerInstance != nil {
			r.PerInstance = int(*p.PerInstance)
		}
	}
	if m := agent.Spec.Multicast; m != nil && m.Network != "" {
		pfx, err := netip.ParsePrefix(m.Network)
		if err != nil || !pfx.Addr().Is4() || !pfx.Addr().IsMulticast() {
			return r, fmt.Errorf("HostAgent %s/%s: spec.multicast.network %q is not an IPv4 multicast CIDR",
				agent.Namespace, agent.Name, m.Network)
		}
		r.Multicast = pfx.Masked()
	}
	if r.PortBase < 1024 || r.PortBase > 65535 || r.PerInstance < 1 {
		return r, fmt.Errorf("HostAgent %s/%s: invalid spec.ports", agent.Namespace, agent.Name)
	}
	return r, nil
}

// slotFits reports whether slot's port block and multicast addresses fit in
// the host's ranges.
func (r hostRanges) slotFits(slot int) error {
	if last := r.PortBase + (slot+1)*r.PerInstance - 1; last > 65535 {
		return fmt.Errorf("slot %d's ports would end at %d, past 65535; lower spec.ports.base or "+
			"spec.ports.perInstance, or spec.capacity.instances: %w", slot, last, ErrHostUnavailable)
	}
	if size := 1 << (32 - r.Multicast.Bits()); (slot+1)*r.PerInstance > size {
		return fmt.Errorf("slot %d's multicast groups do not fit in %s: %w", slot, r.Multicast, ErrHostUnavailable)
	}
	return nil
}

// instanceResources resolves one instance's placeholders.
type instanceResources struct {
	slot      int
	ranges    hostRanges
	socketDir string
	// ports maps a port-block name to its offset and width.
	ports map[string][2]int
	macs  map[string]int
}

// planInstanceResources lays out the port block for every name the
// configs use. Offsets are deterministic (ssh first, then by name), so an
// instance gets the same values on every deploy.
func planInstanceResources(
	configs []any,
	slot int,
	ranges hostRanges,
	socketDir string,
) (*instanceResources, error) {
	widths := map[string]int{}
	macNames := map[string]struct{}{}
	var walkErr error
	for _, c := range configs {
		walkStrings(c, func(s string) {
			for _, m := range placeholderRE.FindAllStringSubmatch(s, -1) {
				kind, name, width := m[1], m[2], m[3]
				if err := checkPlaceholder(m[0], kind, name, width); err != nil {
					walkErr = err
					return
				}
				switch kind {
				case "port":
					n := 1
					if width != "" {
						n, _ = strconv.Atoi(width)
					}
					if prev, ok := widths[name]; ok && prev != n {
						walkErr = fmt.Errorf("${port:%s} is used with widths %d and %d", name, prev, n)
						return
					}
					widths[name] = n
				case "mcast", "mcast_addr", "mcast_port":
					widths[mcastPortName+name] = 1
				case "mac":
					macNames[name] = struct{}{}
				}
			}
		})
	}
	if walkErr != nil {
		return nil, walkErr
	}

	names := make([]string, 0, len(widths))
	for n := range widths {
		names = append(names, n)
	}
	slices.SortFunc(names, func(a, b string) int {
		switch {
		case a == b:
			return 0
		case a == "ssh":
			return -1
		case b == "ssh":
			return 1
		}
		return strings.Compare(a, b)
	})
	res := &instanceResources{
		slot: slot, ranges: ranges, socketDir: socketDir,
		ports: map[string][2]int{}, macs: map[string]int{},
	}
	offset := 0
	for _, n := range names {
		res.ports[n] = [2]int{offset, widths[n]}
		offset += widths[n]
	}
	if offset > ranges.PerInstance {
		return nil, fmt.Errorf("the template needs %d ports per instance but the host's blocks hold %d; "+
			"raise spec.ports.perInstance on the HostAgent", offset, ranges.PerInstance)
	}
	macList := make([]string, 0, len(macNames))
	for n := range macNames {
		macList = append(macList, n)
	}
	slices.Sort(macList)
	if len(macList) > 256 {
		return nil, fmt.Errorf("the template uses %d ${mac:…} names, at most 256 are supported", len(macList))
	}
	for i, n := range macList {
		res.macs[n] = i
	}
	return res, nil
}

func checkPlaceholder(full, kind, name, width string) error {
	switch {
	case kind == "slot" && (name != "" || width != ""):
		return fmt.Errorf("%s: ${slot} takes no name", full)
	case kind != "slot" && name == "":
		return fmt.Errorf("%s: a name is required", full)
	case kind != "port" && width != "":
		return fmt.Errorf("%s: only ${port:NAME:N} takes a width", full)
	case width != "":
		if n, err := strconv.Atoi(width); err != nil || n < 1 {
			return fmt.Errorf("%s: the width must be a positive number", full)
		}
	}
	return nil
}

func (r *instanceResources) port(name string) int {
	return r.ranges.PortBase + r.slot*r.ranges.PerInstance + r.ports[name][0]
}

func (r *instanceResources) mcastAddr(name string) string {
	idx := r.slot*r.ranges.PerInstance + r.ports[mcastPortName+name][0]
	a := r.ranges.Multicast.Addr().As4()
	v := uint32(a[0])<<24 | uint32(a[1])<<16 | uint32(a[2])<<8 | uint32(a[3])
	v += uint32(idx)
	return netip.AddrFrom4([4]byte{byte(v >> 24), byte(v >> 16), byte(v >> 8), byte(v)}).String()
}

// value resolves one placeholder. numeric reports whether it is a number.
func (r *instanceResources) value(kind, name string) (string, bool, error) {
	switch kind {
	case "slot":
		return strconv.Itoa(r.slot), true, nil
	case "port":
		return strconv.Itoa(r.port(name)), true, nil
	case "mcast_port":
		return strconv.Itoa(r.port(mcastPortName + name)), true, nil
	case "mcast_addr":
		return r.mcastAddr(name), false, nil
	case "mcast":
		return r.mcastAddr(name) + ":" + strconv.Itoa(r.port(mcastPortName+name)), false, nil
	case "socket":
		p := path.Join(r.socketDir, name)
		if len(p) > maxSunPath {
			return "", false, fmt.Errorf("${socket:%s} would be %s, %d bytes, longer than the %d a Unix "+
				"socket path allows; use a shorter name or base directory", name, p, len(p), maxSunPath)
		}
		return p, false, nil
	case "mac":
		if r.slot > 0xffff {
			return "", false, fmt.Errorf("${mac:%s}: slot %d is too large for a MAC", name, r.slot)
		}
		return fmt.Sprintf("02:4a:53:%02x:%02x:%02x", r.slot>>8, r.slot&0xff, r.macs[name]), false, nil
	}
	return "", false, fmt.Errorf("unknown placeholder kind %q", kind)
}

// resolve substitutes placeholders throughout v.
func (r *instanceResources) resolve(v any) (any, error) {
	switch t := v.(type) {
	case string:
		if m := placeholderRE.FindStringSubmatch(t); m != nil && m[0] == t {
			s, numeric, err := r.value(m[1], m[2])
			if err != nil {
				return nil, err
			}
			if numeric {
				n, _ := strconv.Atoi(s)
				return n, nil
			}
			return s, nil
		}
		var err error
		out := placeholderRE.ReplaceAllStringFunc(t, func(ph string) string {
			m := placeholderRE.FindStringSubmatch(ph)
			s, _, e := r.value(m[1], m[2])
			if e != nil && err == nil {
				err = e
			}
			return s
		})
		return out, err
	case map[string]any:
		out := make(map[string]any, len(t))
		for k, e := range t {
			rv, err := r.resolve(e)
			if err != nil {
				return nil, err
			}
			out[k] = rv
		}
		return out, nil
	case []any:
		out := make([]any, len(t))
		for i, e := range t {
			rv, err := r.resolve(e)
			if err != nil {
				return nil, err
			}
			out[i] = rv
		}
		return out, nil
	default:
		return v, nil
	}
}

func walkStrings(v any, fn func(string)) {
	switch t := v.(type) {
	case string:
		fn(t)
	case map[string]any:
		for _, e := range t {
			walkStrings(e, fn)
		}
	case []any:
		for _, e := range t {
			walkStrings(e, fn)
		}
	}
}

func hasPlaceholder(v any) bool {
	s, ok := v.(string)
	return ok && placeholderRE.MatchString(s)
}

// fixedHostPortKeys are option names whose value binds a host port.
var fixedHostPortKeys = []string{"listen", "addr.port", "local.port"}

// checkSharedNetwork refuses literal host ports and multicast groups in the
// places it can recognise, for instances that share a host's network stack:
// hostfwd host ports, and a backend's listen, mcast, addr.port and
// local.port. It cannot see into free-form argument strings.
func checkSharedNetwork(driver string, v any) error {
	var err error
	var walk func(key string, v any)
	walk = func(key string, v any) {
		if err != nil {
			return
		}
		switch t := v.(type) {
		case map[string]any:
			if key == "hostfwd" {
				for fwd, e := range t {
					if m, ok := e.(map[string]any); ok {
						if hp, set := m["hostport"]; set && !hasPlaceholder(hp) {
							err = fmt.Errorf("driver %q: hostfwd.%s.hostport is a fixed host port; instances "+
								"sharing a host need \"${port:%s}\"", driver, fwd, fwd)
							return
						}
					}
				}
			}
			for k, e := range t {
				switch {
				case k == "mcast" && !hasPlaceholder(e):
					err = fmt.Errorf("driver %q: mcast %v is a fixed group; instances sharing a host "+
						"need \"${mcast:NAME}\"", driver, e)
					return
				case slices.Contains(fixedHostPortKeys, k) && !hasPlaceholder(e) && !isUnixAddress(e):
					err = fmt.Errorf("driver %q: %s %v is a fixed host port; instances sharing a host "+
						"need a ${port:NAME} or ${socket:NAME} placeholder", driver, k, e)
					return
				}
				walk(k, e)
			}
		case []any:
			for _, e := range t {
				walk(key, e)
			}
		}
	}
	walk("", v)
	return err
}

func isUnixAddress(v any) bool {
	s, ok := v.(string)
	return ok && (strings.HasPrefix(s, "unix:") || strings.HasPrefix(s, "/"))
}

// pinMulticastToLoopback keeps multicast segments on the host. Without
// localaddr, a QEMU multicast backend sends through the host's default
// route (on macOS, 239.0.0.0/8 goes out en0), so segments on different
// hosts of a LAN could merge. It sets localaddr=127.0.0.1 on socket
// backends with mcast, and local.host=127.0.0.1 on dgram backends whose
// remote host is a ${mcast_addr:…}; a different value is refused.
func pinMulticastToLoopback(driver string, v any) error {
	var err error
	var walk func(v any)
	walk = func(v any) {
		if err != nil {
			return
		}
		switch t := v.(type) {
		case map[string]any:
			pin := func(key string) {
				switch cur, set := t[key]; {
				case !set:
					t[key] = "127.0.0.1"
				case cur != "127.0.0.1":
					err = fmt.Errorf("driver %q: %s %v would let a multicast segment leave the host; "+
						"it must be 127.0.0.1", driver, key, cur)
				}
			}
			if _, ok := t["mcast"]; ok {
				pin("localaddr")
			}
			if rh, ok := t["remote.host"].(string); ok && strings.Contains(rh, "${mcast_addr:") {
				pin("local.host")
			}
			for _, e := range t {
				walk(e)
			}
		case []any:
			for _, e := range t {
				if s, ok := e.(string); ok && strings.Contains(s, "mcast=") && !strings.Contains(s, "localaddr=127.0.0.1") {
					err = fmt.Errorf("driver %q: argument %q sets a multicast group without "+
						"localaddr=127.0.0.1, which would let the segment leave the host", driver, s)
					return
				}
				walk(e)
			}
		}
	}
	walk(v)
	return err
}

// applyResources resolves placeholders in every driver's config. When
// shared is true (instances share the host's network stack) and fixed host
// ports are not explicitly allowed, it first refuses fixed ports and groups.
// Multicast is pinned to the loopback interface in every case.
func applyResources(
	drivers []virtualtargetv1alpha1.DriverConfig,
	res *instanceResources,
	shared, allowFixed bool,
) ([]virtualtargetv1alpha1.DriverConfig, error) {
	out := make([]virtualtargetv1alpha1.DriverConfig, len(drivers))
	for i, d := range drivers {
		out[i] = d
		if d.Config == nil || d.Config.Raw == nil {
			continue
		}
		var cfg any
		if err := json.Unmarshal(d.Config.Raw, &cfg); err != nil {
			return nil, fmt.Errorf("unmarshal config for driver %q: %w", d.Name, err)
		}
		if shared && !allowFixed {
			if err := checkSharedNetwork(d.Name, cfg); err != nil {
				return nil, err
			}
		}
		if err := pinMulticastToLoopback(d.Name, cfg); err != nil {
			return nil, err
		}
		resolved, err := res.resolve(cfg)
		if err != nil {
			return nil, fmt.Errorf("driver %q: %w", d.Name, err)
		}
		raw, err := json.Marshal(resolved)
		if err != nil {
			return nil, err
		}
		out[i].Config = &apiextensionsv1.JSON{Raw: raw}
	}
	return out, nil
}

// planForDrivers plans resources for the placeholders the drivers use.
func planForDrivers(
	drivers []virtualtargetv1alpha1.DriverConfig,
	slot int,
	ranges hostRanges,
	socketDir string,
) (*instanceResources, error) {
	configs := make([]any, 0, len(drivers))
	for _, d := range drivers {
		if d.Config == nil || d.Config.Raw == nil {
			continue
		}
		var cfg any
		if err := json.Unmarshal(d.Config.Raw, &cfg); err != nil {
			return nil, fmt.Errorf("unmarshal config for driver %q: %w", d.Name, err)
		}
		configs = append(configs, cfg)
	}
	return planInstanceResources(configs, slot, ranges, socketDir)
}

// allowFixedHostPorts reads parameters.allowFixedHostPorts, an escape hatch
// for hosts that run one instance at a time.
func allowFixedHostPorts(mergedParameters map[string]any) bool {
	v, _ := mergedParameters["allowFixedHostPorts"].(bool)
	return v
}

// instanceEnv is where an instance's placeholders resolve: its slot, the
// host's ranges, where its sockets go, and whether it shares the host's
// network stack.
type instanceEnv struct {
	Slot      int
	Ranges    hostRanges
	SocketDir string
	Shared    bool
}

// resolveDrivers plans and applies placeholders for env.
func resolveDrivers(
	drivers []virtualtargetv1alpha1.DriverConfig,
	env instanceEnv,
	mergedParameters map[string]any,
) ([]virtualtargetv1alpha1.DriverConfig, error) {
	res, err := planForDrivers(drivers, env.Slot, env.Ranges, env.SocketDir)
	if err != nil {
		return nil, err
	}
	return applyResources(drivers, res, env.Shared, allowFixedHostPorts(mergedParameters))
}
