"""Verify immutable service catalogs without phone source or server dependencies."""
import gzip
import hashlib
import json
from pathlib import Path

PHONE_DATA = Path(__file__).with_name('phone_data')


def validate_phone_assets(directory=None):
    root = Path(directory) if directory is not None else PHONE_DATA
    manifest = json.loads((root / 'manifest.json').read_text())
    for name, expected in manifest['files'].items():
        if Path(name).name != name or not name.endswith('.json'):
            raise ValueError('Invalid catalog manifest filename')
        path = root / (name + '.gz')
        content = gzip.decompress(path.read_bytes())
        if hashlib.sha256(content).hexdigest() != expected:
            raise ValueError(f'Service phone catalog hash mismatch: {name}')
        json.loads(content)
    return {'version': manifest['version'], 'files': len(manifest['files'])}
