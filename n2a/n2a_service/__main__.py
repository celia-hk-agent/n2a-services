import argparse
import json
import logging
import os
import signal
from pathlib import Path

from .runtime import Runtime
from .server import Server


def main():
    parser = argparse.ArgumentParser(description='N2A independent environment service')
    parser.add_argument('command', nargs='?', choices=['serve', 'create', 'export'], default='serve')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=3100)
    parser.add_argument('--tasks', type=Path, default=Path('task_packages'))
    parser.add_argument('--runs', type=Path, default=Path('runs/n2a'))
    parser.add_argument('--task', default='meeting-task')
    parser.add_argument('--run')
    parser.add_argument('--user-policy', choices=['manual', 'inactive', 'approve', 'reject'], default='manual')
    parser.add_argument('--auto-run', action='store_true', help='Create and start one isolated experiment on service startup')
    parser.add_argument('--wait-for-agent', action='store_true', help='Initialize auto-run now; start events only after agent.ready')
    parser.add_argument('--static', type=Path, help='Serve compiled runtime/infra pages from this directory')
    parser.add_argument('--start-mode', choices=['auto', 'manual'], default='auto')
    parser.add_argument('--debug', action='store_true', help='Allow operator injections and require explicit run.finish')
    parser.add_argument('--post-task-ms', type=int, default=0, help='Keep the phone and Agent session alive after freezing scenario results')
    parser.add_argument('--user-input-mode', choices=['direct', 'visual'], default='direct')
    parser.add_argument('--clock-mode', choices=['event', 'realtime', 'demo'], default='event', help='Phone time: event jumps only, 1x elapsed time between jumps, or demo pacing (frozen, jumps per event)')
    parser.add_argument('--audio-delivery', choices=['clock','playback'], default='clock')
    parser.add_argument('--real-phone', action='store_true', help='Enable local Studio PSTN transport for ordinary Hong Kong numbers')
    parser.add_argument('--enable-rollback', action='store_true', help='Record settled scenario boundaries for operator forks')
    parser.add_argument('--restore-seed', type=Path, help='Operator-created rollback seed; never a task-supplied file')
    args = parser.parse_args()
    runtime = Runtime(args.runs, args.tasks)
    if args.command == 'create':
        print(json.dumps(runtime.create(args.task, user_policy=args.user_policy, user_input_mode=args.user_input_mode, audio_delivery=args.audio_delivery, real_phone=args.real_phone, clock_mode=args.clock_mode), ensure_ascii=False, indent=2))
    elif args.command == 'export':
        print(json.dumps(runtime.export(args.run), ensure_ascii=False, indent=2))
    else:
        logging.basicConfig(level=logging.INFO)
        with Server((args.host, args.port), runtime, os.environ.get('N2A_OPERATOR_TOKEN'), args.static,
                    planner_token=os.environ.get('N2A_PLANNER_TOKEN')) as server:
            if args.auto_run:
                token = os.environ.get('N2A_AGENT_TOKEN')
                if not token:
                    parser.error('--auto-run requires N2A_AGENT_TOKEN')
                created = runtime.create(args.task, agent_token=token, user_policy=args.user_policy, wait_for_agent=args.wait_for_agent, start_mode=args.start_mode, debug=args.debug, user_input_mode=args.user_input_mode, post_task_ms=args.post_task_ms, audio_delivery=args.audio_delivery, real_phone=args.real_phone, restore_seed=json.loads(args.restore_seed.read_text()) if args.restore_seed else None, rollback_enabled=args.enable_rollback, clock_mode=args.clock_mode)
                server.active_run = created['runId']
                if not args.wait_for_agent:
                    runtime.call(server.active_run, 'scenario.start')
            server.start_scheduler()
            print(f'N2A API listening at http://{args.host}:{args.port}; run files: {runtime.root}', flush=True)
            # docker stop sends SIGTERM; leave serve_forever normally so unwritten commits are flushed.
            signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass


if __name__ == '__main__':
    main()
