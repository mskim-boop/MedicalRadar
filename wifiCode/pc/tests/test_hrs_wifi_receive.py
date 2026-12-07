import base64
from io import BytesIO
from pathlib import Path
import ssl
from tempfile import TemporaryDirectory
import unittest

from hrs_wifi_receive import CIPHER, CONFIG, HEADER, IDENTITY, config_command, receive_session, tls_context


def envelope(sequence, payload, channel=2):
    return HEADER.pack(b'R8BR', channel, len(payload), sequence) + payload


def handshake(key, client_key):
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    response, request = ssl.MemoryBIO(), ssl.MemoryBIO()
    server = tls_context(key).wrap_bio(incoming, outgoing, server_side=True)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.maximum_version = ssl.TLSVersion.TLSv1_2
    context.set_ciphers(CIPHER)
    context.set_psk_client_callback(lambda hint: (IDENTITY, client_key))
    client = context.wrap_bio(response, request)
    for _ in range(8):
        pending = 0
        for endpoint, sender, receiver in [(client, request, incoming), (server, outgoing, response)]:
            try:
                endpoint.do_handshake()
            except ssl.SSLWantReadError:
                pending += 1
            receiver.write(sender.read())
        if not pending:
            return server, client, request, incoming
    raise AssertionError('TLS handshake is incomplete')


class WifiCaptureTests(unittest.TestCase):
    def test_config_fits_existing_usb_line_with_maximum_credentials(self):
        key = bytes(range(32))
        command = config_command('a' * 32, 'b' * 63, '192.168.10.42', 55010, key)
        self.assertLessEqual(len(command), 255)
        config = CONFIG.unpack(base64.b64decode(command.removeprefix('WIFI_CONFIG:')))
        self.assertEqual(config, (b'a' * 32 + b'\0', b'b' * 63 + b'\0\0',
                                  bytes([192, 168, 10, 42]), 55010, key.hex().encode() + b'\0'))

    def test_sequence_wrap_and_gap_keep_exact_payload_in_separate_files(self):
        chunks = envelope(0xffffffff, b'\0R8BR') + envelope(0, b'\xff\x01') + envelope(2, b'tail')
        with TemporaryDirectory() as directory:
            path = Path(directory)
            self.assertEqual(receive_session(BytesIO(chunks), path, report=lambda _: None), 11)
            self.assertEqual({file.read_bytes() for file in path.glob('*.bin')}, {b'\0R8BR\xff\x01', b'tail'})

    def test_truncated_wire_chunk_never_appends_partial_payload(self):
        chunks = envelope(1, b'ok') + envelope(2, b'truncated')[:-2]
        with TemporaryDirectory() as directory:
            path = Path(directory)
            with self.assertRaises(EOFError):
                receive_session(BytesIO(chunks), path, report=lambda _: None)
            self.assertEqual([file.read_bytes() for file in path.glob('*.bin')], [b'ok'])

    def test_command_channel_is_rejected(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            with self.assertRaises(ValueError):
                receive_session(BytesIO(envelope(1, b'PING', channel=1)), path)
            self.assertEqual(list(path.iterdir()), [])

    @unittest.skipUnless(getattr(ssl, 'HAS_PSK', False), 'TLS-PSK is unavailable')
    def test_tls_carries_radar_bytes_and_rejects_wrong_key(self):
        key = bytes(range(32))
        with self.assertRaises(ssl.SSLError):
            handshake(key, bytes(reversed(key)))
        server, client, request, incoming = handshake(key, key)
        raw = bytes(range(256)) * 384
        received = BytesIO()
        for seq, start in enumerate(range(0, len(raw), 1024)):
            chunk = envelope(seq, raw[start:start + 1024])
            self.assertEqual(client.write(chunk), len(chunk))
            incoming.write(request.read())
            received.write(server.read(len(chunk)))
        received.seek(0)
        with TemporaryDirectory() as directory:
            path = Path(directory)
            self.assertEqual(receive_session(received, path, report=lambda _: None), len(raw))
            self.assertEqual([file.read_bytes() for file in path.glob('*.bin')], [raw])
