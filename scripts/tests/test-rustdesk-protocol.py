#!/usr/bin/env python3
"""Offline round-trip checks for RustDesk protobuf and length-prefix formats."""
import base64
import socket
import subprocess
import sys
import threading
import unittest
from unittest import mock

from lib.test_helpers import REPO_ROOT, load_script_module

probe = load_script_module('probe', REPO_ROOT / 'scripts' / 'rustdesk-protocol-probe.py')


class _FakeTcpSocket:
    def __init__(self, responses=None, recv_exc=None):
        self._buf = bytearray()
        for item in (responses or ()):
            self._buf.extend(item)
        self._recv_exc = recv_exc
        self.sent = bytearray()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def sendall(self, data):
        self.sent.extend(data)

    def recv(self, n):
        if self._recv_exc is not None:
            raise self._recv_exc
        if not self._buf:
            return b''
        chunk = bytes(self._buf[:n])
        del self._buf[:n]
        return chunk

    def close(self):
        pass


class _FakeUdpSocket:
    def __init__(self, advertised_relay):
        self._replies = [
            probe.blob(16, probe.number(1, 0) + probe.number(2, 1)),
            probe.blob(7, probe.number(2, 0)),
            probe.blob(9, probe.blob(2, advertised_relay)),
        ]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def settimeout(self, _timeout):
        pass

    def connect(self, _addr):
        pass

    def send(self, _data):
        return 0

    def recv(self, _size):
        return self._replies.pop(0)


class WireCodecTests(unittest.TestCase):
    def test_protobuf_integers(self):
        for value in [0, 127, 128, 16383, 16384, 65535]:
            self.assertEqual(probe.decode(probe.number(3, value)), {3: value})

    def test_nested_messages(self):
        encoded = probe.blob(18, probe.blob(1, 'peer') + probe.blob(6, 'public-key'))
        self.assertEqual(probe.decode(probe.decode(encoded)[18]), {1: b'peer', 6: b'public-key'})

    def test_decode_rejects_truncated_frames(self):
        truncated_blob = probe.varint((1 << 3) | 2) + probe.varint(10) + b'abc'
        with self.assertRaises(ValueError):
            probe.decode(truncated_blob)
        with self.assertRaises(ValueError):
            probe.decode(b'\x80')

    def test_tcp_header_boundaries(self):
        for size in [0, 63, 64, 16383, 16384]:
            a, b = socket.socketpair()
            with a, b:
                payload = b'x' * size
                a.settimeout(5)
                b.settimeout(5)
                writer = threading.Thread(target=a.sendall, args=(probe.frame(payload),))
                writer.start()
                try:
                    self.assertEqual(probe.read_frame(b), payload)
                finally:
                    writer.join(timeout=5)
                self.assertFalse(writer.is_alive())

    def test_closed_socket_is_not_success(self):
        a, b = socket.socketpair()
        a.close()
        with b:
            with self.assertRaises(EOFError):
                probe.read_frame(b)

    def _run_with_fake_network(self, host, advertised_relay, *, relay=None, bad_recv=b'', bad_recv_exc=None):
        key = base64.b64encode(b'\x01' * 32).decode()
        relay_pair_raw = socket.socketpair()

        def create_connection(addr, timeout=8):
            _target_host, port = addr
            if port in (21115, 21116):
                if port == 21115:
                    return _FakeTcpSocket([probe.frame(probe.blob(21, probe.number(1, 40001)))])
                # 21116 is called for NAT reflection, wrong-key rejection, and punch request
                idx = state['21116']
                state['21116'] += 1
                if idx == 0:
                    return _FakeTcpSocket([probe.frame(probe.blob(21, probe.number(1, 40002)))])
                if idx == 1:
                    return _FakeTcpSocket([probe.frame(probe.blob(11, probe.number(3, 3)))])
                return _FakeTcpSocket([])
            if port == 21117:
                idx = state['21117']
                state['21117'] += 1
                if idx == 0:
                    return relay_pair[0]
                if idx == 1:
                    return relay_pair[1]
                return _FakeTcpSocket([bad_recv] if bad_recv else [], recv_exc=bad_recv_exc)
            raise AssertionError(f'unexpected port {port}')

        state = {'21116': 0, '21117': 0}

        # Strip the relay handshake frame each side sends before echoing raw payload.
        class _RelayPeer:
            def __init__(self, sock):
                self._sock = sock
                self._handshake_sent = False

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self._sock.close()
                return False

            def sendall(self, data):
                if not self._handshake_sent:
                    self._handshake_sent = True
                    return
                self._sock.sendall(data)

            def recv(self, n):
                return self._sock.recv(n)

        relay_pair = (_RelayPeer(relay_pair_raw[0]), _RelayPeer(relay_pair_raw[1]))
        try:
            with mock.patch.object(probe.socket, 'gethostbyname', return_value='198.51.100.10'), \
                 mock.patch.object(probe.socket, 'create_connection', side_effect=create_connection), \
                 mock.patch.object(probe.socket, 'socket', return_value=_FakeUdpSocket(advertised_relay)), \
                 mock.patch.object(probe.time, 'sleep'):
                kwargs = {'relay': relay} if relay is not None else {}
                return probe.run(host, key, **kwargs)
        finally:
            relay_pair_raw[0].close()
            relay_pair_raw[1].close()

    def test_parameterized_relay_and_tcp_rst_rejection(self):
        result = self._run_with_fake_network(
            'relay.example',
            'relay.example:21117',
            bad_recv_exc=ConnectionResetError('peer reset'),
        )
        self.assertEqual(result['tests']['hbbs_advertises_relay']['relay'], 'relay.example:21117')
        self.assertTrue(result['tests']['hbbr_rejects_wrong_key']['pass'])

        override = self._run_with_fake_network(
            'relay.example',
            'edge.example:21117',
            relay='edge.example:21117',
        )
        self.assertEqual(override['tests']['hbbs_advertises_relay']['relay'], 'edge.example:21117')

        with self.assertRaises(RuntimeError):
            self._run_with_fake_network('relay.example', 'wrong.example:21117')

    def test_runtime_checks_remain_enforced_under_python_dash_O(self):
        script = f"""
import base64, importlib.util, socket
spec = importlib.util.spec_from_file_location('probe', {str(REPO_ROOT / 'scripts' / 'rustdesk-protocol-probe.py')!r})
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)
try:
    probe.run('relay.example', base64.b64encode(b'short').decode())
except RuntimeError:
    pass
else:
    raise SystemExit('invalid key check was disabled under -O')
a, b = socket.socketpair()
with a, b:
    oversize = ((1024 * 1024) << 2) | 3
    a.sendall(oversize.to_bytes(4, 'little'))
    try:
        probe.read_frame(b)
    except RuntimeError:
        pass
    else:
        raise SystemExit('frame size check was disabled under -O')
"""
        proc = subprocess.run([sys.executable, '-O', '-c', script], capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)


if __name__ == '__main__':
    unittest.main()
