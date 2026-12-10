"""Native HTTP tools for N2A v2 (standard library only; no MCP)."""
import json
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import Request, urlopen


class N2ATransportError(RuntimeError):
    """The response was not received in full; a write's outcome may be unknown."""


class N2AClient:
    def __init__(self, base_url='http://127.0.0.1:3100', run_id=None, token=None, timeout=30):
        self.base_url = base_url.rstrip('/')
        self.run_id, self.token, self.turn_id = run_id, token, None
        self.timeout = timeout

    def request(self, path, payload=None):
        headers = {'Content-Type': 'application/json'}
        if self.token:
            headers['Authorization'] = 'Bearer ' + self.token
        req = Request(self.base_url + path, data=None if payload is None else json.dumps(payload).encode(), headers=headers)
        try:
            try:
                response = urlopen(req, timeout=self.timeout)
            except HTTPError as error:
                response = error
            with response:
                result = json.load(response)
        except HTTPException as error:
            # Never accept a partial body or replay a possibly completed write.
            raise N2ATransportError('N2A service response was interrupted before it was complete') from error
        if not result.get('ok'):
            raise RuntimeError(result.get('error', {}).get('message', str(result)))
        return result['data']

    def create(self, task_id='meeting-task', user_policy='manual'):
        result = self.request('/api/n2a/runs', {'taskId': task_id, 'userPolicy': user_policy})
        self.run_id = result['runId']
        return result  # Agent token is returned once; distribute it only to the Agent.

    def call(self, method, params=None, **kwargs):
        if params is not None and kwargs:
            raise ValueError('Use a params object or keyword arguments, not both')
        result = self.request('/api/n2a/call', {'runId': self.run_id, 'method': method,
                                              'params': params if params is not None else kwargs, 'turnId': self.turn_id})
        if method == 'agent.turn.next' and result and result.get('turnId'):
            self.turn_id = result['turnId']
        return result
