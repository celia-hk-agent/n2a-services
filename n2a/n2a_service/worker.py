"""External mock Agent process: claim notifications, call tools, finish each turn."""
import argparse
import json
import os
import time
from .client import N2AClient

# Keep this client-side implementation free of environment/database dependencies.
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', default=os.environ.get('N2A_URL', 'http://127.0.0.1:3100'))
    parser.add_argument('--run', default=os.environ.get('N2A_RUN_ID'))
    parser.add_argument('--delay', type=float, default=1.8)
    args = parser.parse_args()
    client = N2AClient(args.url, args.run, os.environ.get('N2A_AGENT_TOKEN'))
    if not client.run_id:
        client.run_id = client.request('/api/n2a/session')['runId']
    if client.call('agent.context')['waitForAgent']:
        client.call('agent.ready', metadata={'agent': 'mock', 'transport': 'http'})
    from .mock import respond
    while True:
        info = client.call('run.info')
        if info['phase'] in {'completed', 'timeout', 'failed'}:
            print(json.dumps(info), flush=True)
            return 0 if info['phase'] == 'completed' else 1
        turn = client.call('agent.turn.next')
        if turn:
            time.sleep(args.delay)
            try:
                respond(client.call, turn)
                print(json.dumps({'eventId': turn['eventId'], 'status': 'finished'}), flush=True)
            except RuntimeError as error:
                try:
                    client.call('agent.turn.finish', outcome='failed', summary=str(error)[:1800])
                except RuntimeError:
                    pass  # A deadline may have already revoked the turn.
                raise
        else:
            time.sleep(.25)


if __name__ == '__main__':
    raise SystemExit(main())
