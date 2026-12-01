"""Standalone N2A HTTP service. Run storage and the scheduler do not need a browser."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import logging
import mimetypes
from pathlib import Path
import secrets
import threading
from urllib.parse import unquote, urlsplit

from jsonschema.exceptions import ValidationError
from .mock import tick_mock
from .simuser import tick_simulated_user
from .judge import tick_judge
from .npc import tick_npcs
from .scheduler_agent import tick_scheduler
from .runtime import now
from .storage import flush_all

log = logging.getLogger('n2a')


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, runtime, operator_token=None, static_root=None, planner_token=None):
        if address[0] not in {'127.0.0.1', 'localhost', '::1'} and not operator_token:
            raise ValueError('Set N2A_OPERATOR_TOKEN when listening on a non-loopback address')
        self.runtime, self.operator_token = runtime, operator_token
        # Optional N2A_PLANNER_TOKEN: a credential limited to script.plan.claim/submit for an external planner worker.
        self.planner_token = planner_token or None
        self.active_run = None
        self.static_root = Path(static_root).resolve() if static_root else None
        self.stopping = threading.Event()
        super().__init__(address, Handler)

    def scheduler(self):
        while not self.stopping.wait(.2):
            for path in self.runtime.root.glob('run-*/state.json'):
                run_id = path.parent.name
                try:
                    self.runtime.tick(run_id)
                    self.runtime.npcs.dispatch(run_id)
                    tick_mock(self.runtime, run_id)
                    tick_simulated_user(self.runtime, run_id)
                    tick_judge(self.runtime, run_id)
                    tick_npcs(self.runtime, run_id)
                    tick_scheduler(self.runtime, run_id)
                except Exception as error:
                    log.exception('Run %s failed', run_id)
                    with self.runtime.lock, self.runtime.store(run_id).transaction() as (db, state, config):
                        if state['phase'] in {'completed', 'timeout', 'failed'}:
                            continue
                        state.update(phase='failed', auto=False, error=str(error))
                        for turn in state['turns']:
                            if turn['status'] in {'queued', 'running'}:
                                turn.update(status='failed', outcome='failed', summary='Runtime error', finishedAt=now())
                                self.runtime.capture_turn(db, state, turn, 'after_failure')
                        self.runtime.audit(db, state, 'runtime.error', {'error': str(error)}, 'scheduler')

    def start_scheduler(self):
        self.worker = threading.Thread(target=self.scheduler, name='n2a-scheduler', daemon=True)
        self.worker.start()

    def server_close(self):
        self.stopping.set()
        self.runtime.npcs.close()
        if hasattr(self, 'worker'):
            self.worker.join(timeout=12)
        flush_all()  # Commits are written by a background thread; keep them on shutdown.
        super().server_close()


class Handler(BaseHTTPRequestHandler):
    server_version = 'N2A/2'

    def log_message(self, format, *args):
        # Avoid logging bearer tokens, prompts or message contents.
        if args and str(args[0]).startswith('POST'):
            return

    def send(self, status, value):
        body = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        self.wfile.write(body)

    def role(self, run_id=None):
        token = self.headers.get('Authorization', '').removeprefix('Bearer ')
        operator = self.server.operator_token
        if operator and secrets.compare_digest(token, operator):
            return 'operator'
        planner = self.server.planner_token
        if token and planner and secrets.compare_digest(token, planner):
            return 'planner'
        if token and run_id and self.server.runtime.authorize(run_id, token):
            return 'agent'
        if not token and not operator and ipaddress.ip_address(self.client_address[0]).is_loopback:
            forwarded = self.headers.get('X-Forwarded-For', '')
            try:
                local = all(ipaddress.ip_address(value.strip()).is_loopback for value in forwarded.split(',') if value.strip())
            except ValueError:
                local = False
            if local:
                return 'operator'
        raise PermissionError('Invalid or missing bearer token')

    def handle_request(self, post):
        try:
            path = urlsplit(self.path).path
            if not post and path == '/health':
                return self.send(200, {'ok': True, 'data': {'service': 'N2A', 'version': 2}})
            if not post and not path.startswith('/api/') and self.server.static_root:
                relative = unquote(path).lstrip('/') or 'runtime.html'
                root = self.server.static_root
                target = (root / relative).resolve()
                if not target.is_relative_to(root) or not target.is_file() or any(p.startswith('.') for p in Path(relative).parts):
                    return self.send(404, {'ok': False, 'error': {'message': 'File not found'}})
                content = target.read_bytes()
                self.send_response(200)
                self.send_header('Content-Type', mimetypes.guess_type(target)[0] or 'application/octet-stream')
                self.send_header('Content-Length', str(len(content)))
                self.send_header('Cache-Control', 'no-cache')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.end_headers()
                self.wfile.write(content)
                return
            # Protect local operator mode from cross-origin requests and DNS rebinding.
            allowed_hosts = {'localhost', '127.0.0.1', '::1'}
            if not self.server.operator_token and urlsplit('http://' + self.headers.get('Host', '')).hostname not in allowed_hosts:
                raise PermissionError('Loopback Host required')
            origin = self.headers.get('Origin')
            if origin and (urlsplit(origin).hostname not in allowed_hosts or urlsplit(origin).scheme not in {'http', 'https'}):
                raise PermissionError('Origin not allowed')
            payload = {}
            if post:
                if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
                    raise ValueError('Content-Type must be application/json')
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= 1024 * 1024:
                    raise ValueError('Request must be 1 byte–1 MiB')
                payload = json.loads(self.rfile.read(size))
                if not isinstance(payload, dict):
                    raise ValueError('Request must be an object')
            run_id = payload.get('runId') or payload.get('session')
            if not post and path == '/api/n2a/session':
                run_id = self.server.active_run
                if not run_id:
                    raise ValueError('No auto-run session; use the runId returned when creating an experiment')
            role = self.role(run_id)
            runtime = self.server.runtime
            if not post and path == '/api/n2a/session':
                result = runtime.call(run_id, 'run.info', role=role)
            elif post and path in {'/api/n2a/call', '/api/agent/call'}:
                result = runtime.call(run_id, payload.get('method'), payload.get('params'), role, payload.get('turnId'))
            elif role != 'operator':
                raise PermissionError('Operator endpoint')
            elif not post and path == '/api/n2a/tasks':
                result = runtime.packages()
            elif path == '/api/n2a/runs':
                result = runtime.create(payload.get('taskId'), user_policy=payload.get('userPolicy', 'manual')) if post else runtime.list_runs()
            elif post and path == '/api/n2a/export':
                result = runtime.export(run_id)
            else:
                return self.send(404, {'ok': False, 'error': {'message': 'Unknown endpoint'}})
            self.send(200, {'ok': True, 'data': result})
        except PermissionError as error:
            self.send(403, {'ok': False, 'error': {'message': str(error)}})
        except (ValueError, KeyError, FileNotFoundError, ValidationError) as error:
            self.send(400, {'ok': False, 'error': {'message': str(error)}})
        except Exception:
            log.exception('API request failed')
            self.send(500, {'ok': False, 'error': {'message': 'Internal service error; check server log'}})

    def do_GET(self):
        self.handle_request(False)

    def do_POST(self):
        self.handle_request(True)
