"""Truncated transport responses are never accepted or automatically replayed."""
from http.client import IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import unittest

from n2a_service.client import N2AClient, N2ATransportError


class ClientTransportTests(unittest.TestCase):
    def test_truncated_get_and_post_are_rejected_without_replaying_writes(self):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def respond(self):
                requests.append(self.command)
                self.rfile.read(int(self.headers.get('Content-Length', 0)))
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', '100')
                self.end_headers()
                # Even a complete JSON prefix cannot satisfy an incomplete body.
                self.wfile.write(b'{"ok":true,"data":{"executed":true}}')
                self.wfile.flush()
                self.close_connection = True

            do_GET = respond
            do_POST = respond

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        client = N2AClient(f'http://127.0.0.1:{server.server_port}')
        for payload in [None, {'method': 'write-once'}]:
            with self.subTest(payload=payload), self.assertRaises(N2ATransportError) as error:
                client.request('/api/test', payload)
            self.assertIsInstance(error.exception.__cause__, IncompleteRead)
        self.assertEqual(requests, ['GET', 'POST'])


if __name__ == '__main__':
    unittest.main()
