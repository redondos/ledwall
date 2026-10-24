"""Open Pixel Control server: Chromatik's native "opc"/"tcp" output."""
import socket

from ledwall.geometry import Geometry
from ledwall.sink.frame import LatestFrame, recv_exact, rgb888_to_frame

def opc_reader(listen: str, port: int, mailbox: LatestFrame, stats: dict,
               geo: Geometry, cap: float = 1.0):
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((listen, port))
    srv.listen(1)
    print(f"[opc] listening on {listen}:{port}")
    while True:
        conn, addr = srv.accept()
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        print(f"[opc] client connected: {addr[0]}:{addr[1]}")
        try:
            while True:
                head = recv_exact(conn, 4)
                if head is None:
                    break
                _channel, command, len_hi, len_lo = head
                length = (len_hi << 8) | len_lo
                payload = recv_exact(conn, length)
                if payload is None:
                    break
                if command != 0:  # only SET_PIXEL_COLORS
                    continue
                frame, duty = rgb888_to_frame(payload, geo, cap)
                if frame is None:
                    stats["badsize"] = length // 3
                    continue
                stats["rx"] += 1
                stats["duty"] = duty
                mailbox.put(frame)
        finally:
            conn.close()
            print("[opc] client disconnected")
