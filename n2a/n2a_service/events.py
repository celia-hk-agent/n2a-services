"""Event delivery contracts shared by task loading and operator debug injection."""
import json
from pathlib import Path
from jsonschema import Draft202012Validator, FormatChecker


def mode(event):
    return event.get('mode', 'notify' if event.get('notify', True) else 'silence')


def validate_event(event):
    schema = json.loads((Path(__file__).resolve().parents[1] / 'task_packages/schemas/scenario.schema.json').read_text())
    Draft202012Validator(schema['properties']['events']['items'], format_checker=FormatChecker()).validate(event)
