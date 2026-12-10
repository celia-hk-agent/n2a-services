"""Installed clients and schemas work without application or Harbor imports."""
import json
from pathlib import Path
import subprocess
import sys


def test_public_client_does_not_load_server_or_harbor():
    program = '''
import sys
from n2a_protocol.client import N2AClient, N2ATransportError
from n2a_service.client import N2AClient as LegacyClient, N2ATransportError as LegacyError
from n2a_service.api_catalog import catalog
assert LegacyClient is N2AClient and LegacyError is N2ATransportError
assert catalog()
assert not any(x in sys.modules for x in ('n2a_service.server', 'n2a_service.runtime', 'harbor', 'jsonschema', 'yaml'))
'''
    subprocess.run([sys.executable, '-I', '-c', program], check=True)


def test_phone_assets_have_reviewed_content_hashes():
    from n2a_service.assets import validate_phone_assets
    from n2a_service.phone import asset
    assert validate_phone_assets() == {'version': 1, 'files': 17}
    assert isinstance(asset('defaults'), dict)


def test_installed_task_schema_and_runtime_publish_complete_run(tmp_path):
    from n2a_service.package import SCHEMAS, load_package
    from n2a_service.runtime import Runtime
    fixture = Path(__file__).parent / 'fixtures/meeting-task'
    assert (SCHEMAS / 'task.schema.json').is_file()
    assert load_package(fixture / 'task.json')
    runtime = Runtime(tmp_path / 'runs', fixture.parent)
    created = runtime.create('meeting-task', start_mode='manual')
    state = json.loads((tmp_path / 'runs' / created['runId'] / 'state.json').read_text())
    assert state['state']['phase'] == 'ready'
    assert state['configuration']['task']['id'] == 'meeting-task'
