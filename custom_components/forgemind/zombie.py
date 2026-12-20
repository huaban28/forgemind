"""Stale ("zombie") cloud job assessment + the admin-cleared marker.

v1.5.0 (2026-12-20). Incident: a cloud job was sent,
receipt accepted_verified, then Anycubic Cloud kept reporting it
downloading 0% for 40+ min (a normal download takes ~18 s) with heater
targets 0, current_status available, is_busy False, is_available True
and latest_project_print_in_progress True (the Downloading enum counts
as in progress). The printer itself was idle; cancel x3 and a power
cycle did not clear the record. v1.4.x read print_in_progress as
"printing", so the Start gate blocked with printer_busy forever and the
card showed Printing 0%.

This module is pure (no Home Assistant imports): state.py, engine.py
and __init__.py all call assess() so the gate, the press-time preflight
and the verify loop agree on one definition.

A job is STALE only when ALL of these hold (anything missing, unknown
or odd => not stale, i.e. it stays an ordinary busy block):
  printer online, available, not busy, not paused; the latest project
  is in progress with print_status downloading/checking; progress is a
  real number == 0; created_timestamp is a valid past epoch at least
  STALE_AFTER_SECONDS old; both heater targets are real numbers == 0;
  the job has a non-empty name and an int project id.

Stale never auto-clears. An admin, after checking the printer screen
and the Anycubic app, calls forgemind.clear_zombie_job with the
exact job name; that writes zombie_cleared.json naming this exact job
instance (name + project id + created_timestamp). Only then, and only
while the job STILL meets every stale condition, is it treated as idle
('cleared'). If that same job instance shows any sign of life
(progress, heating, preheating/printing, busy, paused, unavailable,
missing data) it is 'resurrected': a hard alarm that blocks Start. A
marker for any other job never makes a busy printer idle. Nothing here
sends any cloud order; clearing only changes how our gate reads it.
"""
import json,math,os,stat,time
from pathlib import Path

# A normal cloud download of a ForgeMind plate takes ~18 s; 10 minutes is
# >30x that, so a job still at 0% downloading/checking after this long
# with heaters off is not plausibly about to start on its own.
STALE_AFTER_SECONDS=600
STALE_STATUSES=('downloading','checking')
MARKER_NAME='zombie_cleared.json'
MARKER_LIMIT=4096
MARKER_REASON='stale_downloading'
KINDS=('none','stale','cleared','resurrected','busy')

def _get(obj,name):
    # Fail closed: a missing or raising attribute reads as None (unknown).
    if obj is None:return None
    try:return getattr(obj,name,None)
    except Exception:return None

def _real(value):
    # A real finite number; bool is an int subclass but never a number here.
    return (isinstance(value,(int,float)) and not isinstance(value,bool)
            and math.isfinite(value))

def _first(*values):
    for value in values:
        if value is not None:return value
    return None

def marker_path(base):
    return Path(base)/'forgemind_receipts'/MARKER_NAME

def valid_marker(marker):
    """True only for a well-typed marker; anything else is no clear."""
    return (isinstance(marker,dict)
            and isinstance(marker.get('project_name'),str)
            and bool(marker['project_name'])
            # Project.id is int(id) in anycubic_cloud 2.9.12: int only.
            and type(marker.get('project_id')) is int
            and _real(marker.get('created_timestamp'))
            and marker['created_timestamp']>0
            and isinstance(marker.get('print_status'),str)
            and _real(marker.get('cleared_at'))
            and marker.get('reason')==MARKER_REASON)

def _matches(marker,name,project_id,created):
    # Exact job instance: same name AND id AND created_timestamp. A
    # same-name/id job with a different created_timestamp is a different
    # instance: neither cleared nor resurrected.
    return (valid_marker(marker) and isinstance(name,str)
            and type(project_id) is int and _real(created)
            and marker['project_name']==name
            and marker['project_id']==project_id
            and marker['created_timestamp']==created)

def assess(printer,cleared=None,now=None):
    """Classify the printer's latest job. Returns a dict:
      kind      'none' | 'stale' | 'cleared' | 'resurrected' | 'busy'
      name,id,created,status,progress,age,nozzle,bed   (as read)
      signs     why the stale conditions do NOT all hold (empty if stale)
      message   human text for stale/cleared/resurrected, else None
    Local attribute reads only (no cloud call)."""
    now=time.time() if now is None else now
    project=_get(printer,'latest_project')
    in_progress=_get(printer,'latest_project_print_in_progress')
    paused=_get(printer,'latest_project_print_is_paused')
    busy=_get(printer,'is_busy')
    name=_first(_get(project,'name'),_get(printer,'latest_project_name'))
    project_id=_get(project,'id')
    created=_first(_get(project,'created_timestamp'),
                   _get(printer,'latest_project_created_timestamp'))
    status=_first(_get(printer,'latest_project_print_status'),
                  _get(project,'print_status'))
    progress=_first(_get(printer,'latest_project_progress_percentage'),
                    _get(project,'progress_percentage'))
    # Printer-level conveniences fall back to the printer's own setpoints.
    nozzle=_first(_get(printer,'latest_project_target_nozzle_temp'),
                  _get(project,'target_nozzle_temp'))
    bed=_first(_get(printer,'latest_project_target_hotbed_temp'),
               _get(project,'target_hotbed_temp'))
    age=None
    if _real(created) and created>0 and created<=now:age=int(now-created)
    out=dict(kind='none',name=name if isinstance(name,str) else None,
             id=project_id,created=created,status=status,progress=progress,
             age=age,nozzle=nozzle,bed=bed,signs=[],message=None)
    if not (bool(in_progress) or bool(paused) or bool(busy)):
        # Nothing presented as running: no zombie. A marker for a job the
        # cloud finally finished/failed/dropped is harmless history.
        return out
    signs=out['signs']
    if _get(printer,'printer_online') is not True:signs.append('printer offline')
    if _get(printer,'is_available') is not True:signs.append('printer not available')
    if busy:signs.append('printer busy')
    if paused:signs.append('job paused')
    if in_progress is not True:signs.append('job not in progress')
    if status not in STALE_STATUSES:signs.append(f'status {status}')
    if not _real(progress):signs.append('progress unknown')
    elif progress!=0:signs.append(f'progress {progress:g}%')
    if age is None:signs.append('job age unknown')
    elif age<STALE_AFTER_SECONDS:signs.append(f'job only {age} s old')
    for label,value in (('nozzle',nozzle),('bed',bed)):
        if not _real(value):signs.append(f'{label} target unknown')
        elif value!=0:signs.append(f'{label} target {value:g} °C')
    if not (isinstance(name,str) and name):signs.append('job name unknown')
    if type(project_id) is not int:signs.append('job id unknown')
    matched=_matches(cleared,name,project_id,created)
    if matched:
        out['kind']='resurrected' if signs else 'cleared'
    else:
        out['kind']='busy' if signs else 'stale'
    if out['kind']=='stale':out['message']=stale_message(out)
    elif out['kind']=='cleared':out['message']=cleared_message(out)
    elif out['kind']=='resurrected':out['message']=resurrected_message(out)
    return out

# ---- messages (never claim a stale job is printing) ----
def _minutes(age):
    return f'{age//60} min' if isinstance(age,int) else 'an unknown time'
def stale_message(z):
    return (f"Stale cloud job {z['name']}: Anycubic Cloud has shown it "
            f"{z['status']} at 0% for {_minutes(z['age'])} with heaters off "
            'and the printer reporting available. Start print stays '
            'blocked and this will NOT clear by itself. Check the printer '
            'screen and the Anycubic app show no real job, then an admin '
            'can run the forgemind.clear_zombie_job service with '
            f"job_name {z['name']}.")
def cleared_message(z):
    return (f"Warning: cleared stale job {z['name']} is still shown by "
            f"Anycubic Cloud ({z['status']} 0%). It is ignored only while it "
            'stays downloading/checking at 0% with heaters off — watch the '
            'printer.')
def resurrected_message(z):
    signs=', '.join(z['signs']) or 'state changed'
    return (f"ALARM: cleared stale job {z['name']} shows signs of life "
            f'({signs}). Start print is blocked. Check the printer screen '
            'immediately; stop the job or power the printer off if it '
            'heats or prints.')

# ---- cleared marker persistence ----
def make_marker(z,now=None):
    """Marker for exactly the assessed stale job instance."""
    now=time.time() if now is None else now
    marker=dict(project_name=z['name'],project_id=z['id'],
                created_timestamp=z['created'],print_status=z['status'],
                cleared_at=now,reason=MARKER_REASON)
    if not valid_marker(marker):raise ValueError('incomplete zombie marker')
    return marker

def write_cleared(base,marker):
    """Atomic write, like engine.receipt: serialize first, temp file in
    the same dir (O_NOFOLLOW), flush+fsync, chmod 0o644, os.replace."""
    if not valid_marker(marker):raise ValueError('invalid zombie marker')
    body=json.dumps(marker,sort_keys=True).encode()
    if len(body)>MARKER_LIMIT:raise ValueError('zombie marker too large')
    folder=Path(base)/'forgemind_receipts'
    folder.mkdir(exist_ok=True,mode=0o700)
    dest=folder/MARKER_NAME
    tmp=folder/(MARKER_NAME+'.tmp')
    fd=os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_TRUNC|os.O_NOFOLLOW,0o644)
    with os.fdopen(fd,'wb') as f:
        f.write(body)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp,0o644)
    os.replace(tmp,dest)

def read_cleared(base):
    """Validated marker dict or None. Fail closed: missing, symlink,
    non-regular, oversize, corrupt or wrongly typed => None (the zombie
    then blocks as stale; a bad marker is never a clear)."""
    path=marker_path(base)
    try:
        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    except OSError:
        return None
    try:
        with os.fdopen(fd,'rb') as f:
            info=os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or not 0<info.st_size<=MARKER_LIMIT:
                return None
            data=f.read(MARKER_LIMIT+1)
        if len(data)>MARKER_LIMIT:return None
        marker=json.loads(data)
    except Exception:
        return None
    if not valid_marker(marker):return None
    return {k:marker[k] for k in ('project_name','project_id',
                                  'created_timestamp','print_status',
                                  'cleared_at','reason')}
