"""Transports. Each sink has `.transport`, `.name`, `.write(bytes) -> bool`
(True only when the bytes reached the board) and `.close()`."""
from ledwall.sink.frame import LatestFrame, recv_exact, rgb888_to_frame
from ledwall.sink.opc import opc_reader
from ledwall.sink.tcp import TcpSink
from ledwall.sink.usb import SerialSink, find_data_port

__all__ = ["LatestFrame", "SerialSink", "TcpSink", "find_data_port",
           "opc_reader", "recv_exact", "rgb888_to_frame"]
