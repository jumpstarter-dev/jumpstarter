# SNMP Driver

`jumpstarter-driver-snmp` provides functionality for controlling power via
SNMP-enabled PDUs (Power Distribution Units), with SNMPv3 users or SNMP v1/v2c
communities.

## Installation

```{code-block} console
:substitutions:
$ pip3 install --extra-index-url {{index_url}} jumpstarter-driver-snmp
```

## Configuration

Example configuration:

```yaml
export:
  power:
    type: jumpstarter_driver_snmp.driver.SNMPServer
    config:
      host: "pdu.mgmt.com"
      user: "labuser"
      plug: 32
      port: 161
      oid: "1.3.6.1.4.1.13742.6.4.1.2.1.2.1"
      auth_protocol: "NONE"
      auth_key: null
      priv_protocol: "NONE"
      priv_key: null
      timeout: 5.0
```

### Config parameters

| Parameter     | Description                                         | Type  | Required | Default                           |
| ------------- | --------------------------------------------------- | ----- | -------- | --------------------------------- |
| host          | Hostname or IP address of the SNMP-enabled PDU      | str   | yes      |                                   |
| version       | SNMP version: "3", "2c" or "1"                      | str   | no       | "3"                               |
| user          | SNMP v3 username                                    | str   | v3       |                                   |
| community     | SNMP v1/v2c community with write access             | str   | v1/v2c   |                                   |
| plug          | PDU outlet number to control                        | int   | yes      |                                   |
| port          | SNMP port number                                    | int   | no       | 161                               |
| oid           | Base OID for power control                          | str   | no       | "1.3.6.1.4.1.13742.6.4.1.2.1.2.1" |
| auth_protocol | Authentication protocol ("NONE", "MD5", "SHA")      | str   | no       | "NONE"                            |
| auth_key      | Authentication key when auth_protocol is not "NONE" | str   | no       | null                              |
| priv_protocol | Privacy protocol ("NONE", "DES", "AES")             | str   | no       | "NONE"                            |
| priv_key      | Privacy key when priv_protocol is not "NONE"        | str   | no       | null                              |
| on_value      | Integer written to the control OID for power on     | int   | no       | 1                                 |
| off_value     | Integer written to the control OID for power off    | int   | no       | 0                                 |
| timeout       | SNMP timeout in seconds                             | float | no       | 5.0                               |

`plug` is appended to `oid` as is, so for PDUs that number their outlet table
from 0, `plug` is the outlet number minus one.

Most PDUs use the default `1`/`0` for on/off. Some vendors use different
command enums - e.g. APC PowerNet outlet control uses `1`=on/`2`=off, where
the default off value (`0`) is ignored by the PDU; set `off_value: 2` for
those.

### SNMP v1 and v2c

PDUs that only offer SNMP v1 or v2c take a community instead of a user. The
community travels in clear text, so keep such PDUs on a trusted network.

```yaml
export:
  power:
    type: jumpstarter_driver_snmp.driver.SNMPServer
    config:
      host: "pdu.lab"
      version: "1"
      community: "private"
      oid: "1.3.6.1.4.1.1418.4.3.1.4"
      plug: 7
```

This example switches outlet 8 of a Dataprobe iBootBar (firmware 1.5e), which
numbers its outlets from 0 and only offers SNMP v1. Only its write community
may switch outlets. Its SNMP agent runs only while at least one SNMP manager is
enabled in its settings.

A PDU that does not know the community does not answer, so a wrong community
fails as a timeout.

## API Reference

```{eval-rst}
.. autoclass:: jumpstarter_driver_snmp.client.SNMPServerClient()
   :members:
   :show-inheritance:
```

### Examples

Power cycling a device:

```python
snmp_client.cycle(wait=3)
```

Basic power control:

```python
snmp_client.off()
snmp_client.on()
```

Using the CLI:

```shell
j power on
j power off
j power cycle --wait 3
