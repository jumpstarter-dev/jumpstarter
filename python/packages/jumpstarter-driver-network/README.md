# Network Driver

`jumpstarter-driver-network` provides functionality for interacting with network
servers and connections, redirecting DUT network services to the client handling
the lease.

## Installation

```{code-block} console
:substitutions:
$ pip3 install --extra-index-url {{index_url}} jumpstarter-driver-network
```

## Configuration

Example configuration:

```yaml
export:
  network:
    type: jumpstarter_driver_network.driver.TcpNetwork
    config:
      host: 192.168.1.2
      port: 5201
      enable_address: true
```

### Config parameters

| Parameter     | Description                                         | Type  | Required | Default            |
| ------------- | --------------------------------------------------- | ----- | -------- | ------------------ |
| host          | Hostname or IP address of the DUT                   | str   | yes      |                    |
| port          | Port number of the DUT service to connect to        | int   | yes      |                    |
| enable_address | Whether to enable address mode (reporting the DUT host and port to the client) | bool  | no | true   |
| half_close_timeout | When the client stops sending, only the sending side of the connection is closed, so the DUT service can still reply. If the service then sends nothing for this many seconds, the connection is closed; a service that waits for the client to close the connection would otherwise keep it, and whatever it holds for it, after the client has gone. 0 closes the connection as soon as the client stops sending, so such a service is released at once, but a client that then waits for a reply, such as `nc -N`, gets none. `.inf` keeps the connection until the service closes it. Closing can lose data still in flight | float | no | 60 |

`UdpNetwork` takes `host`, `port` and `enable_address`. `UnixNetwork` takes a
required `path` (str), the Unix domain socket to connect to, and `half_close_timeout`;
it has no address mode. `EchoNetwork` takes no parameters.

## API Reference

Network driver classes:

```{eval-rst}
.. autoclass:: jumpstarter_driver_network.driver.TcpNetwork()
```

```{eval-rst}
.. autoclass:: jumpstarter_driver_network.driver.UdpNetwork()
```

```{eval-rst}
.. autoclass:: jumpstarter_driver_network.driver.UnixNetwork()
```

```{eval-rst}
.. autoclass:: jumpstarter_driver_network.driver.EchoNetwork()
```

Client API:

```{eval-rst}
.. autoclass:: jumpstarter_driver_network.client.NetworkClient()
    :members:
```
