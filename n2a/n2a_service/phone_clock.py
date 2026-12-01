"""Run-local 1x phone time; event delivery and execution budgets stay separate.

`demo` time never flows: it jumps to each event's time (and NPC replies add a
fixed step); real-time pacing between events is handled by event delivery.
"""


def flowing(state):
    return (state.get('clock', {}).get('mode') == 'realtime'
            and state['phase'] in {'ready', 'running', 'playground'}
            and not state.get('rollbackFrozen'))


def initialize(state, mode, wall_at):
    if mode == 'realtime':
        state['clock'] = {'mode': mode, 'wallAt': wall_at}
    elif mode == 'demo':
        state['clock'] = {'mode': mode}
    else:
        state.pop('clock', None)


def sync(state, wall_at):
    """Project a read copy, or materialize time in an existing write transaction.

    Idle reads never write a tick to disk. A backward host clock adjustment must
    not advance twice when it catches up. Scenario jumps deliberately reset time.
    """
    if flowing(state):
        anchor = state['clock']['wallAt']
        state['time'] += max(0, wall_at - anchor)
        state['clock']['wallAt'] = max(anchor, wall_at)


def reanchor(state, wall_at):
    """Resume from restored/frozen simulated time, excluding restoration latency."""
    if state.get('clock', {}).get('mode') == 'realtime':
        state['clock']['wallAt'] = wall_at


def demo(state):
    return state.get('clock', {}).get('mode') == 'demo'
