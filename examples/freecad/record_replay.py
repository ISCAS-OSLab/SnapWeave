#!/usr/bin/env python3
"""Replay the FreeCAD desktop trajectory and save Cube checkpoints."""

import base64
import hashlib
import json
import shlex
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk/python"))
from cubesandbox import Sandbox, Template


def save(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    temporary.replace(path)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def window_action_code(spec):
    if spec.get("kind") not in ("close_window", "move_window", "fullscreen_window"):
        raise ValueError("Unsupported window operation")
    if not (spec.get("title_equals") or spec.get("title_suffix")):
        raise ValueError("Specific window operations require an exact title or suffix")
    code = "spec=" + repr(spec) + "\n" + r'''
import subprocess,time,json,re
def run(*args):
    return subprocess.run(args,capture_output=True,text=True,check=True).stdout
def matches():
    found=[]
    active=int(run('xprop','-root','_NET_ACTIVE_WINDOW').split()[-1],16) if spec.get('require_active') else None
    for line in run('wmctrl','-lx').splitlines():
        fields=line.split(None,4)
        if len(fields)==5 and spec['wm_class_contains'].casefold() in fields[2].casefold() and (fields[4]==spec['title_equals'] if spec.get('title_equals') else fields[4].endswith(spec['title_suffix'])):
            if active is None or int(fields[0],16)==active:
                found.append((fields[0],line))
    return found
def frame(wid):
    info=run('xwininfo','-id',wid)
    x=int(re.search(r'Absolute upper-left X:\s*(-?\d+)',info).group(1))
    y=int(re.search(r'Absolute upper-left Y:\s*(-?\d+)',info).group(1))
    gtk=run('xprop','-id',wid,'_GTK_FRAME_EXTENTS')
    shadow=[int(v) for v in gtk.split('=',1)[-1].replace(',',' ').split() if v.isdigit()]
    if len(shadow)==4:return [x+shadow[0],y+shadow[2]]
    ext=run('xprop','-id',wid,'_NET_FRAME_EXTENTS')
    values=[int(v) for v in ext.split('=',1)[-1].replace(',',' ').split() if v.isdigit()]
    return [x-values[0],y-values[2]] if len(values)==4 else [x,y]
found=matches()
if len(found)!=1:
    raise RuntimeError('Expected exactly one target window: '+repr(found)+'; windows='+run('wmctrl','-lx')+'; active='+run('xprop','-root','_NET_ACTIVE_WINDOW'))
wid,line=found[0]
before=frame(wid)
if spec['kind']=='close_window':
    run('wmctrl','-ic',wid)
    deadline=time.monotonic()+10
    while time.monotonic()<deadline:
        if not any(int(line.split()[0],16)==int(wid,16) for line in run('wmctrl','-lx').splitlines()):break
        time.sleep(.1)
    else:raise RuntimeError('Window did not close')
    result=dict(closed_verified=True)
elif spec['kind']=='fullscreen_window':
    import pyautogui
    run('wmctrl','-ia',wid)
    deadline=time.monotonic()+10
    while time.monotonic()<deadline:
        if int(run('xprop','-root','_NET_ACTIVE_WINDOW').split()[-1],16)==int(wid,16):break
        time.sleep(.1)
    else:raise RuntimeError('Target window did not receive focus')
    if '_NET_WM_STATE_FULLSCREEN' not in run('xprop','-id',wid,'_NET_WM_STATE'):
        pyautogui.press('f11')
    deadline=time.monotonic()+10
    while time.monotonic()<deadline:
        if '_NET_WM_STATE_FULLSCREEN' in run('xprop','-id',wid,'_NET_WM_STATE'):break
        time.sleep(.1)
    else:raise RuntimeError('Target window did not enter fullscreen')
    result=dict(fullscreen_verified=True,focus_verified=True)
else:
    target=spec['frame_position']
    run('wmctrl','-ia',wid)
    run('wmctrl','-ir',wid,'-b','remove,maximized_vert,maximized_horz')
    # A window-manager move clamps GNOME windows to the screen. The source
    # gesture intentionally leaves Terminal partly off screen, so perform
    # its title-bar drag relative to the identified visible window frame.
    import pyautogui
    pyautogui.FAILSAFE=False
    time.sleep(.2)
    start=frame(wid)
    anchor=spec['titlebar_offset']
    pyautogui.moveTo(start[0]+anchor[0],start[1]+anchor[1],duration=.5)
    pyautogui.dragTo(target[0]+anchor[0],target[1]+anchor[1],duration=.5)
    time.sleep(.25)
    actual=frame(wid)
    if not all(abs(a-b)<=2 for a,b in zip(actual,target)):
        raise RuntimeError('Window geometry not verified: '+repr(actual))
    active=run('xprop','-root','_NET_ACTIVE_WINDOW')
    if int(active.split()[-1],16)!=int(wid,16):
        raise RuntimeError('Moved window lacks focus')
    result=dict(frame_after=actual,frame_target=target,focus_verified=True)
print(json.dumps(dict(window_id=wid,window=line,operation=spec['kind'],frame_before=before,**result)))
'''
    if spec["kind"] == "close_window" and spec.get("allow_absent"):
        code = code.replace("found=matches()\n", """found=matches()
if not found:
    print(json.dumps(dict(operation=spec['kind'],already_absent=True)))
    raise SystemExit(0)
""", 1)
    return code


def accessible_menu_code(spec):
    if not spec.get('menu_path') or not spec.get('accessible_application'):
        raise ValueError('Menu adaptation requires application and menu path')
    return 'spec=' + repr(spec) + '\n' + r'''
import gi,json,time,pyautogui
gi.require_version('Atspi','2.0')
from gi.repository import Atspi
pyautogui.FAILSAFE=False
def descendants(node,depth=0):
    if depth>12:return
    yield node
    for i in range(node.get_child_count()):
        yield from descendants(node.get_child_at_index(i),depth+1)
def unique(parent,name,role):
    level=[parent]
    for _ in range(13):
        matches=[n for n in level if n.get_name()==name and n.get_role_name()==role]
        if matches:
            if len(matches)!=1:raise RuntimeError('Ambiguous accessible '+role+' '+name)
            return matches[0]
        level=[n.get_child_at_index(i) for n in level for i in range(n.get_child_count())]
    raise RuntimeError('Accessible target missing: '+role+' '+name)
def showing(node):
    return node.get_state_set().contains(Atspi.StateType.SHOWING)
app=unique(Atspi.get_desktop(0),spec['accessible_application'],'application')
node=unique(app,'','menu bar')
path=[]
for index,name in enumerate(spec['menu_path']):
    node=unique(node,name,'menu item')
    path.append(node)
    if index<len(spec['menu_path'])-1:
        candidates=[n for n in descendants(node) if n.get_name()==spec['menu_path'][index+1] and n.get_role_name()=='menu item' and showing(n)]
        if candidates:continue
    if not showing(node):raise RuntimeError('Menu target is not showing: '+node.get_name())
    rect=node.get_extents(Atspi.CoordType.SCREEN)
    if rect.width<=0 or rect.height<=0:raise RuntimeError('Empty menu target geometry')
    actions=node.get_action_iface()
    names=[actions.get_action_name(i) for i in range(actions.get_n_actions())]
    if len(names)!=1 or not actions.do_action(0):
        raise RuntimeError('Accessible menu action failed: '+repr(names))
    time.sleep(.2)
if spec.get('verify_panel'):
    deadline=time.monotonic()+5
    while time.monotonic()<deadline:
        panels=[n for n in descendants(app) if n.get_name()==spec['verify_panel'] and n.get_role_name()=='frame' and showing(n)]
        if len(panels)==1:break
        time.sleep(.1)
    else:raise RuntimeError('Expected panel did not become visible')
print(json.dumps(dict(application=spec['accessible_application'],menu_path=spec['menu_path'],activation_method='AT-SPI menu action',accessible_bounds=[rect.x,rect.y,rect.width,rect.height],verified_panel=spec.get('verify_panel'))))
'''


def application_action_code(spec):
    """Activate a recorded application target without using Dock coordinates."""
    if spec.get("kind") == "accessible_menu":
        return accessible_menu_code(spec)
    if spec.get("kind") in ("close_window", "move_window", "fullscreen_window"):
        return window_action_code(spec)
    if spec.get("kind") != "activate_application":
        raise ValueError("Unsupported desktop action adaptation")
    return "spec=" + repr(spec) + "\n" + '''
import subprocess,time,json,os
def matching_windows():
    result=subprocess.run(['wmctrl','-lx'],capture_output=True,text=True,check=True)
    matches=[]
    for line in result.stdout.splitlines():
        fields=line.split(None,4)
        if len(fields)>=3 and spec['wm_class_contains'].casefold() in fields[2].casefold():
            matches.append((fields[0],line))
    return matches
windows=matching_windows()
launched=False
if not windows:
    with open('/tmp/cube-desktop-application-launch.log','a') as log:
        subprocess.Popen(spec['launch_argv'],cwd='/home/user',
                         stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
    launched=True
deadline=time.monotonic()+30
while time.monotonic()<deadline:
    windows=matching_windows()
    if windows:
        window,line=windows[0]
        subprocess.run(['wmctrl','-ia',window],check=True)
        active=subprocess.run(['xprop','-root','_NET_ACTIVE_WINDOW'],
                              capture_output=True,text=True,check=True).stdout
        try:focused=int(active.split()[-1],16)==int(window,16)
        except ValueError:focused=False
        if focused:
            print(json.dumps(dict(application=spec['application'],window_id=window,
                                  window=line,launched=launched,focus_verified=True)))
            break
    time.sleep(0.1)
else:
    listing=subprocess.run(['wmctrl','-lx'],capture_output=True,text=True).stdout
    try:
        with open('/tmp/cube-desktop-application-launch.log') as log:detail=log.read()[-2000:]
    except FileNotFoundError:detail=''
    raise RuntimeError('Recorded application target did not become active; windows='+
                       listing+'; launcher='+detail)
'''


def record(template_id, assets, run, checkpoint_calls, *, fast=False):
    here = Path(__file__).resolve().parent
    cfg_path = here / "task.json"
    cfg = json.loads(cfg_path.read_bytes())
    actions_path = assets / "opus-actions.jsonl"
    if not actions_path.is_file():
        raise FileNotFoundError(f"Run examples/freecad/import_trace.py to prepare {actions_path}")
    trace = actions_path.read_bytes()
    if hashlib.sha256(trace).hexdigest() != cfg["actions_sha256"]:
        raise ValueError("Unexpected Opus trajectory digest")
    actions = [json.loads(line) for line in trace.splitlines()]
    adaptations = cfg["action_adaptations"]
    for ordinal, spec in adaptations.items():
        original = actions[int(ordinal) - 1]["command"].encode()
        if hashlib.sha256(original).hexdigest() != spec["source_command_sha256"]:
            raise ValueError(f"Unexpected command at adapted call {ordinal}")
    for upload in cfg["uploads"]:
        asset = assets / upload["local_path"]
        if digest(asset) != upload["sha256"]:
            raise ValueError(f"Unexpected task 103 asset: {asset}")
    template = Template.get(template_id)
    if (template.memory_mb and template.memory_mb != 4096) or (
        template.cpu_count and template.cpu_count != 2000
    ):
        raise RuntimeError("Desktop template must report 2000 millicores / 4096 MiB")
    run.mkdir(parents=True, exist_ok=False)
    timing = "fast" if fast else "recorded"
    print(f"Recording timing: {timing}", flush=True)
    manifest = dict(recording_timing=timing, task_id=cfg["task_id"], template_id=template_id, status="starting",
                    task_config_sha256=digest(cfg_path), actions_sha256=cfg["actions_sha256"],
                    snapshots=[], commands=[], cleanup_requested=False)
    (run / "frozen-task-config.json").write_bytes(cfg_path.read_bytes())
    (run / "opus-actions.jsonl").write_bytes(trace)
    path = run / "run-manifest.json"
    save(path, manifest)
    print(f"run directory: {run}", flush=True)
    sandbox = None
    env = dict(DISPLAY=":0", HOME="/home/user", XDG_RUNTIME_DIR="/run/user/1000",
               DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/1000/bus")

    def command(text, user="user"):
        result = sandbox.commands.run(text, user=user, envs=env, timeout=600)
        if result.exit_code:
            raise RuntimeError(f"Guest command exited {result.exit_code}: "
                               f"{result.stderr[-1500:]}")
        return result

    def screenshot(name, require_nonblack=False):
        code = "import pyautogui,io,base64,time\n"
        if require_nonblack:
            code += ("deadline=time.monotonic()+60\n"
                     "while time.monotonic()<deadline:\n"
                     " image=pyautogui.screenshot()\n"
                     " if any(low!=high for low,high in image.convert('RGB').getextrema()):break\n"
                     " time.sleep(0.25)\n"
                     "else:raise RuntimeError('Initial desktop frame remains uniform')\n")
        else:
            code += "image=pyautogui.screenshot()\n"
        code += ("b=io.BytesIO()\nimage.save(b,format='PNG')\n"
                 "print(base64.b64encode(b.getvalue()).decode())\n")
        result = command("python3 -c " + shlex.quote(code))
        (run / name).write_bytes(base64.b64decode(result.stdout.strip(), validate=True))

    try:
        sandbox = Sandbox.create(template_id, timeout=7200)
        manifest["sandbox_id"] = sandbox.sandbox_id
        save(path, manifest)
        command("python3 -c " + shlex.quote(
            "import os; assert os.cpu_count() == 2; "
            "m=int(open('/proc/meminfo').read().split('MemTotal:')[1].split()[0]); "
            "assert 3500*1024 < m < 4200*1024, m"
        ))
        command(cfg["desktop_preflight"])
        # Like the official Cube desktop probe, wait for the desktop itself,
        # rather than treating envd/X-server availability as GUI readiness.
        ready_code = (
            "import subprocess,time\n"
            "deadline=time.monotonic()+120\n"
            "while time.monotonic()<deadline:\n"
            " r=subprocess.run(['wmctrl','-m'],capture_output=True,text=True)\n"
            " if r.returncode==0 and 'GNOME Shell' in r.stdout:break\n"
            " time.sleep(0.25)\n"
            "else:raise RuntimeError('GNOME window manager did not become ready')\n"
        )
        command("python3 -c " + shlex.quote(ready_code))
        # Image import does not run the normal login profile. Restore the
        # image's own locale, including for D-Bus activated GUI applications.
        locale_code = ("import os,json; print(json.dumps({k:os.environ[k] "
                       "for k in ('LANG','LANGUAGE') if k in os.environ}))")
        locale_result = command("set -a\n. /etc/default/locale\nset +a\npython3 -c "
                                + shlex.quote(locale_code))
        image_locale = json.loads(locale_result.stdout)
        env.update(image_locale)
        command("dbus-update-activation-environment " + " ".join(image_locale))
        manifest["image_session_locale"] = image_locale
        save(path, manifest)
        for text in cfg.get("setup_commands", []):
            command(text)
        for upload in cfg["uploads"]:
            sandbox.files.write(upload["guest_path"],
                                (assets / upload["local_path"]).read_bytes(), user="user")
        for text in cfg.get("launch_commands", []):
            command(text)
        for text in cfg.get("readiness_commands", []):
            command(text)
        screenshot("initial.png", require_nonblack=True)
        manifest["status"] = "running"
        started = time.monotonic()
        for action in actions[:max(checkpoint_calls)]:
            deadline = None if fast else started + action["relative_start_seconds"]
            # A late command never causes concurrent catch-up actions.
            while deadline is not None and time.monotonic() < deadline:
                time.sleep(min(0.5, max(0, deadline - time.monotonic())))
            ordinal = action["tool_call_ordinal"]
            adaptation = adaptations.get(str(ordinal))
            if adaptation:
                code = application_action_code(adaptation)
            else:
                code = "import pyautogui\npyautogui.FAILSAFE = False\n" + cfg["input_patch"] + "\n" + action["command"]
            # Unadapted actions remain literal. Any approved replacement
            # retains its original command and target/focus evidence below.
            guest_path = "/tmp/cube-desktop-recorded-action.py"
            sandbox.files.write(guest_path, code, user="user")
            began = time.monotonic()
            result = command("python3 " + shlex.quote(guest_path))
            record = dict(tool_call_ordinal=ordinal, source_step=action["source_step"],
                          source_offset_seconds=action["relative_start_seconds"],
                          scheduled_offset_seconds=None if fast else action["relative_start_seconds"],
                          actual_offset_seconds=began - started,
                          continuation_offset_seconds=began - started,
                          elapsed_seconds=time.monotonic() - began,
                          exit_code=result.exit_code, stdout=result.stdout, stderr=result.stderr,
                          original_command=action["command"], adaptation=adaptation,
                          executed_code_sha256=hashlib.sha256(code.encode()).hexdigest())
            manifest["commands"].append(record)
            screenshot(f"call-{ordinal:04d}.png")
            print(f"task={cfg['task_id']} call={ordinal} source_step={action['source_step']} "
                  f"exit={result.exit_code}", flush=True)
            if ordinal in checkpoint_calls:
                before = time.monotonic()
                snapshot = sandbox.create_snapshot()
                manifest["snapshots"].append(dict(
                    snapshot_id=snapshot.snapshot_id, completed_tool_calls=ordinal,
                    source_step=action["source_step"], snapshot_wall_seconds=time.monotonic() - before,
                    status="ok"))
                print(f"task={cfg['task_id']} call={ordinal} snapshot={snapshot.snapshot_id}", flush=True)
            save(path, manifest)
        manifest["status"] = "complete"
    except BaseException as exc:
        manifest["status"] = "failed"
        manifest["error"] = type(exc).__name__ + ": " + str(exc)
        raise
    finally:
        manifest["finished_at_utc"] = datetime.now(timezone.utc).isoformat()
        if sandbox is not None:
            try:
                sandbox.kill()
                manifest["cleanup_requested"] = True
            finally:
                save(path, manifest)
        save(path, manifest)
