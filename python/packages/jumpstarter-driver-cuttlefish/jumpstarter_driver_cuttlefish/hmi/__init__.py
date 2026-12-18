"""The HMI of a Cuttlefish virtual device: its displays from the device's own WebRTC streamer, and touch, keyboard and
hard keys through the exporter.

This is the Cuttlefish implementation of the HMI interface (``jumpstarter-driver-hmi``), built by the ``hmi:`` option
of :class:`~jumpstarter_driver_cuttlefish.driver.Cuttlefish`. It needs the ``hmi`` extra
(``pip install jumpstarter-driver-cuttlefish[hmi]``); a device without the option imports none of this.

It has the interface's ``webrtc`` transport and **no framed stream**: Cuttlefish's host already encodes every display
for its WebRTC streamer, and an encoder in the guest (scrcpy) would cost a virtual machine what a host encoder does
not. So nothing is encoded twice and nothing runs in the guest:

``operator``
    The operator's HTTP polling API (``/infra_config``, ``/polled_connections``), which is the device's signaling, and
    the translation between its messages and the interface's. Pure ``requests``: no WebRTC stack.
``peer``
    One viewer's session (:class:`~jumpstarter_driver_hmi.source.WebRtcPeer`) on a polled connection.
``input``
    The exporter's own connection to the streamer (``aiortc``), which takes no video and exists to pass the
    interface's input events on, on the streamer's ``input-channel`` and ``device-control`` data channels.
``source`` and ``driver``
    The :class:`~jumpstarter_driver_hmi.source.HmiSource` and the ``CuttlefishHmi`` driver.
``fakes``
    A fake operator and streamer, for tests.
"""
