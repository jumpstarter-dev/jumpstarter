"""The HMI of a QEMU machine: its display and its keyboard and pointer, through QEMU's own VNC server.

This is the QEMU implementation of the HMI interface (``jumpstarter-driver-hmi``). It is built by the ``hmi:`` option
of :class:`~jumpstarter_driver_qemu.driver.Qemu` and needs the ``hmi`` extra
(``pip install jumpstarter-driver-qemu[hmi]``). A machine without the option never imports the HMI package or Pillow:
the modules that use them (``driver``, ``source`` and the test ``fakes``) are imported only when an HMI is built or
used, and the ones that do not (``rfb``, the RFB client protocol, and ``keys``, the key tables) can be used on their
own. PyAV, whose libx264 encodes the H.264 stream (``h264``), is imported only when the HMI is first asked which codecs
it has: an exporter without it has an HMI in MJPEG.
"""
