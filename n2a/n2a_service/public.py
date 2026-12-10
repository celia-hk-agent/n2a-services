"""Versioned host-facing service interface (v1).

Live state mutations use N2A HTTP, never this interface. Hosts may validate task
packages, read schemas and inspect already-frozen evidence without a daemon.
"""
from .package import load_package
from .calendar import READ_PARAMS as CALENDAR_READS
from .phone_catalog import READ_PARAMS as PHONE_READS
from .api_reference import reference_catalog
from .phone_numbers import hong_kong_number
from .npcs import routes, fictional_number
from .storage import RunStore
from . import scheduler_agent as planner_contract
from .script import Draft
from .assets import validate_phone_assets

INTERFACE_VERSION = 1


def read_frozen_checkpoint(path, seq):
    """Read an operator-owned archived bundle; never mutate or create a run."""
    return next((row for row in RunStore(path).load()['eventSnapshots'] if row['seq'] == seq), None)

__all__ = ['planner_contract', 'Draft', 'INTERFACE_VERSION', 'load_package', 'validate_phone_assets', 'CALENDAR_READS', 'PHONE_READS',
           'reference_catalog', 'hong_kong_number', 'routes', 'fictional_number', 'read_frozen_checkpoint']
