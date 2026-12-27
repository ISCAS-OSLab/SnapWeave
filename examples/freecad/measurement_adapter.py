"""FreeCAD trace adapter and synchronized desktop replay."""
import hashlib
import shlex
import time
from typing import Any

from cubesandbox import Sandbox
from record_replay import application_action_code

OUTPUT_TAIL_CHARS = 4096


def clipped_output(value: str) -> dict[str, Any]:
    encoded = value.encode(errors="replace")
    return {
        "bytes": len(encoded),
        "sha256": hashlib.sha256(encoded).hexdigest(),
        "tail": value[-OUTPUT_TAIL_CHARS:],
        "truncated": len(value) > OUTPUT_TAIL_CHARS,
    }


def replay_branch(
    sandbox: Sandbox,
    branch: dict[str, Any],
    start_event: Any,
    time_scale: float,
    command_timeout: float,
    *, stop_event=None,
) -> dict[str, Any]:
    commands = branch["commands"]
    start_event.wait()
    replay_started = time.monotonic()
    first_timestamp = commands[0]["timestamp"] if commands else None
    records: list[dict[str, Any]] = []
    for command in commands:
        if first_timestamp is not None and command["timestamp"] is not None:
            target = replay_started + time_scale * (
                float(command["timestamp"]) - float(first_timestamp)
            )
            remaining = target - time.monotonic()
            if remaining > 0:
                if stop_event is None:
                    time.sleep(remaining)
                else:
                    stop_event.wait(remaining)
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError("Replay stopped before next action")
        started = time.monotonic()
        record: dict[str, Any] = {
            "ordinal": command["ordinal"],
            "scheduled_offset_seconds": (
                time_scale * (float(command["timestamp"]) - float(first_timestamp))
                if first_timestamp is not None and command["timestamp"] is not None
                else 0.0
            ),
            "actual_start_offset_seconds": started - replay_started,
            "command": command["command"],
        }
        try:
            result = sandbox.commands.run(command["command"], timeout=command_timeout)
            record.update(
                {
                    "elapsed_seconds": time.monotonic() - started,
                    "exit_code": result.exit_code,
                    "stdout": clipped_output(result.stdout or ""),
                    "stderr": clipped_output(result.stderr or ""),
                }
            )
        except Exception as exc:
            record.update(
                {
                    "elapsed_seconds": time.monotonic() - started,
                    "exception": f"{type(exc).__name__}: {exc}",
                }
            )
        records.append(record)
    return {
        "label": branch["label"],
        "snapshot_id": branch["snapshot_id"],
        "command_count": len(commands),
        "elapsed_seconds": time.monotonic() - replay_started,
        "commands": records,
    }


def flatten_desktop_actions(trajectory):
    result = []
    cfg = trajectory['config']
    for action in trajectory['actions']:
        n = action['tool_call_ordinal']
        adaptation = cfg.get('action_adaptations', {}).get(str(n))
        if adaptation:
            if hashlib.sha256(action['command'].encode()).hexdigest() != adaptation['source_command_sha256']:
                raise ValueError('Adaptation original action mismatch')
            code = application_action_code(adaptation)
        else:
            code = 'import pyautogui\npyautogui.FAILSAFE=False\n' + cfg['input_patch'] + '\n' + action['command']
        compile(code, '<desktop action>', 'exec')
        result.append(dict(ordinal=n-1, timestamp=action['relative_start_seconds'],
                           command='python3 -c ' + shlex.quote(code),
                           desktop_source_call=n, desktop_original_command=action['command'],
                           desktop_adaptation=adaptation, desktop_locale=trajectory['locale']))
    return result


def build_desktop_groups(manifest, actions, count):
    snapshots = {s['completed_tool_calls']: s for s in manifest['snapshots'] if s['status']=='ok'}
    groups = []
    frontier = manifest['desktop_checkpoint_frontier']
    if len(frontier)!=3 or frontier!=sorted(set(frontier)):
        raise ValueError('Expected three distinct increasing desktop checkpoints')
    for i, n in enumerate(frontier):
        group_count = count
        commands=actions[n:n+group_count]
        if len(commands)!=group_count:
            raise ValueError('Insufficient desktop continuation')
        groups.append(dict(label=f'C{n}',source_index=i,source_id=snapshots[n]['snapshot_id'],
                           start_ordinal=n,end_ordinal_exclusive=n+group_count,commands=commands))
    return groups


def run_desktop_command(sandbox, command, env, **kwargs):
    """Keep action code out of execve's limited per-argument space."""
    argv = shlex.split(command)
    if len(argv) != 3 or argv[:2] != ['python3', '-c']:
        raise ValueError('Expected one generated Desktop Python action')
    guest_path = '/tmp/cube-desktop-measurement-action.py'
    code = argv[2]
    sandbox.files.write(guest_path, code, user='user')
    launch = ('python3 ' + shlex.quote(guest_path) +
              ' > /tmp/cube-desktop-measurement.stdout 2> /tmp/cube-desktop-measurement.stderr; '
              'action_status=$?; cat /tmp/cube-desktop-measurement.stdout; '
              'cat /tmp/cube-desktop-measurement.stderr >&2; exit "$action_status"')
    return sandbox.commands.run(launch,
                                user='user', envs=env, **kwargs)


def replay_desktop_branch(sandbox, branch, start_event, time_scale, command_timeout,
                          *, stop_event=None):
    # Retain the shared scheduler, timing records and output/exception handling.
    # Only SDK command identity/environment differ from shell-based workloads.
    locale = branch['commands'][0]['desktop_locale']
    env = dict(DISPLAY=':0',HOME='/home/user',XDG_RUNTIME_DIR='/run/user/1000',
               DBUS_SESSION_BUS_ADDRESS='unix:path=/run/user/1000/bus',**locale)

    class DesktopCommands:
        def run(self, command, **kwargs):
            return run_desktop_command(sandbox, command, env, **kwargs)

    class DesktopSandbox:
        sandbox_id=sandbox.sandbox_id
        commands=DesktopCommands()

    result = replay_branch(DesktopSandbox(), branch, start_event, time_scale, command_timeout,
                           stop_event=stop_event)
    result['desktop_execution'] = dict(
        transport='guest-script-file',
        command_timing='includes script upload and process execution',
        code_sha256=[hashlib.sha256(shlex.split(c['command'])[2].encode()).hexdigest()
                     for c in branch['commands']])
    expected = {c['ordinal']: c.get('desktop_expected_exit_code', 0) for c in branch['commands']}
    source_calls = {c['ordinal']: c['desktop_source_call'] for c in branch['commands']}
    failed = [
        f"call {source_calls[c['ordinal']]} (expected exit {expected[c['ordinal']]}, got {c.get('exit_code')}): "
        f"{c.get('exception') or (c.get('stderr') or {}).get('tail') or (c.get('stdout') or {}).get('tail') or 'no output'}"
        for c in result['commands']
        if c.get('exception') or c.get('exit_code') != expected[c['ordinal']]
    ]
    if failed:
        raise RuntimeError(f"Desktop branch {branch['label']} failed:\n" + "\n".join(failed))
    return result
