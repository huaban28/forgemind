"""Pure status/state logic for the ForgeMind single-button UX.

No Home Assistant imports: everything here is unit-testable on a plain VM.
__init__.py owns the guarded sequence (admin check, lock, claim, one send,
verify); this module owns what the status sensor shows and why a press was
refused, so every refusal has a distinct state/reason/message instead of a
generic "Blocked".

States (sensor.forgemind_status):
  idle               no staged print waiting
  staged             a fresh staged print is waiting for the Start press
                     (also used after a successful old-style preflight,
                     reason='preflight_ok')
  preflight          Start pressed; checking staged print / printer / ACE
  sending            plate claimed; uploading + sending the one order
  verifying          order sent; watching the printer for our job
  accepted_verified  printer shows job ForgeMind_<plate_id>
  accepted           Anycubic acked (msgid) but job not seen within 90 s
  uncertain          sent (or possibly sent) but not confirmed; never retry
  already_submitted  Start pressed again for a plate already sent
  declined           staged print was declined via the decline service
  blocked            refused before anything was sent; see reason/message

v1.4.0: the Start button is available (not greyed) only when a staged
print is ready AND the printer is idle. Status carries a printer-gate
snapshot (printer_idle/printer_reason, refreshed by __init__ from the
Anycubic coordinator/entity listeners and the 15 s tick; reading the
cached printer attrs is local, no cloud call). gate_info() derives
start_available, the dashboard colour (green ready/accepted, amber
preflight/sending/verifying/printing, red blocked/uncertain or a staged
print that cannot start, grey idle/no job) and the gate-adjusted
display message/reason the sensor publishes, so the sensor always
explains why Start is greyed. A blocked press whose cause was a
transient printer/ACE condition returns to 'staged' (button available
again) once the printer is idle / the ACE slot checks out, inside the
staged window; every other blocked/final/in-progress state keeps the
button unavailable. The press itself still runs every safety gate.

v1.5.0 (2026-12-20, stale-job incident, see zombie.py): Anycubic Cloud
kept a cloud job at downloading 0% for 40+ min with heaters off
on an idle printer; v1.4.x called it printing and greyed Start forever.
printer_idle()/classify_printer() now consult zombie.assess(): a job
that is downloading/checking at 0%, >=10 min old, heaters 0, printer
available and not busy/paused, is reported as reason
'stale_downloading' (red, label 'Stale job', never 'Printing'; Start
still blocked; NO auto-clear -- the message tells the admin to check
the printer screen/app and run forgemind.clear_zombie_job). Only
after that explicit clear, and only while the exact same job instance
stays inert, is the printer idle again (reason 'zombie_cleared', Start
available but amber with a watch-the-printer warning). If the cleared
job shows any sign of life the reason is 'zombie_resurrected': a red
'Zombie alarm' in every state, Start blocked, never auto-recovered.
Missing/unknown data never reads as stale or cleared (fail closed).
"""
import json,logging,os,re,time
from pathlib import Path
try:
    from .zombie import assess
except ImportError:  # loaded top-level by the tests (impl/ on sys.path)
    from zombie import assess

_LOGGER=logging.getLogger(__name__)

STATES=('idle','staged','preflight','sending','verifying',
        'accepted_verified','accepted','uncertain','already_submitted',
        'declined','blocked')
IN_PROGRESS=('preflight','sending','verifying')
READY_REASONS=('staged','preflight_ok')
# Blocked reasons that may clear without re-staging: the request was not
# consumed, so once the cause is gone the same staged print is ready
# again. ACE reasons additionally need the slot to check out (ace_ok).
ACE_BLOCKED=('ace_check_failed','ace_slot_empty','ace_slot_not_ready',
             'ace_material','ace_mapping_failed')
# 'stale_downloading' recovers once an admin clears the stale job (or
# the cloud drops it) inside the staged window. 'zombie_resurrected' is
# deliberately NOT here: that alarm verdict stays until the staged
# window expires via the normal tick path.
RECOVERABLE_BLOCKED=('printer_busy','printer_offline','printer_unavailable',
                     'printer_check_timeout','printer_not_found',
                     'integration_unavailable',
                     'stale_downloading')+ACE_BLOCKED
KEEP=object()  # set() field sentinel: leave the current value alone

# ---- human-readable messages (the obvious feedback the operator asked for) ----
def idle_message():
    return 'No staged print. Ask your agent to stage one.'
def staged_message(grams,slot):
    amount=f'{grams:g} g PLA, ' if isinstance(grams,(int,float)) else ''
    return (f'Staged print ready: {amount}ACE slot {slot}. Check the bed is '
            'clear, then press Start print (bed clear).')
def preflight_message():
    return 'Checking staged print, printer and ACE…'
def sending_message(plate_id):
    return f'Sending job ForgeMind_{plate_id} to the printer…'
def verifying_message(plate_id):
    return f'Sent — verifying job ForgeMind_{plate_id} on the printer…'
def already_submitted_message(plate_id,sent_at):
    when=''
    if isinstance(sent_at,(int,float)) and not isinstance(sent_at,bool):
        when=' at '+time.strftime('%H:%M %Z',time.localtime(sent_at))
    return (f'Already submitted — job ForgeMind_{plate_id} was sent{when}. '
            'Do not press again.')
def in_progress_message(phase):
    return (f'Already in progress: {phase}… Wait for it to finish; '
            'do not press again.')
def no_staged_message():
    return 'No staged print inside its ten-minute window. Ask your agent to re-stage.'
def expired_message():
    return 'Staged print expired — ask your agent to re-stage'
def admin_message():
    return 'Direct administrator confirmation required'
def version_message(installed,pin):
    return (f'Anycubic Cloud integration is version {installed}, not the '
            f'verified {pin}. Print refused before anything was sent; '
            'the request was not consumed.')
def declined_message():
    return 'This staged print was declined. Ask your agent to re-stage if you want it.'
def uncertain_message(plate_id):
    return (f'Order sent but job ForgeMind_{plate_id} was not confirmed on the '
            'printer. Check the printer and Anycubic Cloud. Do not press again.')

class Status:
    """Shared status object (hass.data[DOMAIN]['status']).

    set() is called from the event loop before each phase of the start
    sequence; registered listeners (the sensor entity) are notified
    synchronously so the dashboard flips immediately, before the next
    cloud await. A broken listener must never break the print sequence,
    so listener exceptions are logged and swallowed here.

    generation increments on every set()/touch(): the periodic tick
    captures it before its executor scan and discards the scan result
    if it changed meanwhile, so a stale scan can never overwrite a
    status an action (or a newer tick) published after the scan started.
    """
    def __init__(self,now=None):
        self.generation=0
        self.state='idle'
        self.message=idle_message()
        self.reason='idle'
        self.slot=None
        self.grams=None
        self.plate_id=None
        self.request_id=None  # internal only; not a sensor attribute
        self.staged_at=None
        self.expires_at=None
        # Printer-gate snapshot: None until the first refresh, which
        # fails closed (Start unavailable, colour grey while checking).
        self.printer_idle=None
        self.printer_reason=None
        self.printer_message=None
        self.updated_at=time.time() if now is None else now
        self._listeners=[]
    def register(self,callback):
        if callback not in self._listeners:self._listeners.append(callback)
        return lambda:self.unregister(callback)
    def unregister(self,callback):
        if callback in self._listeners:self._listeners.remove(callback)
    def _notify(self):
        for callback in list(self._listeners):
            try:callback()
            except Exception:
                _LOGGER.exception('ForgeMind status listener failed')
    def set(self,state,message,reason,slot=KEEP,grams=KEEP,plate_id=KEEP,
            request_id=KEEP,staged_at=KEEP,expires_at=KEEP,now=None):
        if state not in STATES:raise ValueError(f'unknown status state {state!r}')
        self.state=state;self.message=message;self.reason=reason
        for name,value in (('slot',slot),('grams',grams),('plate_id',plate_id),
                           ('request_id',request_id),('staged_at',staged_at),
                           ('expires_at',expires_at)):
            if value is not KEEP:setattr(self,name,value)
        self.updated_at=time.time() if now is None else now
        self.generation+=1
        self._notify()
    def touch(self,now=None):
        # Re-publish unchanged state (refreshes seconds_left on the sensor).
        self.updated_at=time.time() if now is None else now
        self.generation+=1
        self._notify()
    def apply_printer_gate(self,idle,reason,message,ace_ok=None,now=None):
        """Record a printer-idle snapshot; notify only on a real change
        (coordinator updates can be frequent). Returns 'recovered' when
        a transiently blocked staged print becomes ready again, 'gate'
        when the snapshot changed, else None. Never clobbers an
        in-progress or final state: those keep their message, only the
        snapshot (hence colour/availability) moves."""
        now=time.time() if now is None else now
        changed=(self.printer_idle,self.printer_reason)!=(idle,reason)
        self.printer_idle=idle;self.printer_reason=reason
        self.printer_message=message
        if self.state=='blocked' and self.reason in RECOVERABLE_BLOCKED \
                and self.request_id and isinstance(self.expires_at,(int,float)) \
                and now<self.expires_at and idle \
                and (ace_ok is True if self.reason in ACE_BLOCKED else True):
            # Cause cleared inside the window: ready again. Snapshot is
            # already updated, so listeners see Start available at once.
            self.set('staged',staged_message(self.grams,self.slot),'staged',
                     now=now)
            return 'recovered'
        if changed:
            self.updated_at=now
            self.generation+=1
            self._notify()
            return 'gate'
        return None
    def attributes(self,now=None):
        now=time.time() if now is None else now
        left=None
        if isinstance(self.expires_at,(int,float)):
            left=max(0,int(self.expires_at-now))
        gate=gate_info(self,now=now)
        return dict(message=gate['message'],reason=gate['reason'],
                    slot=self.slot,grams=self.grams,plate_id=self.plate_id,
                    staged_at=self.staged_at,expires_at=self.expires_at,
                    seconds_left=left,updated_at=self.updated_at,
                    start_available=gate['available'],color=gate['color'],
                    display_label=gate['display_label'],
                    printer_idle=self.printer_idle,
                    printer_reason=self.printer_reason)

# ---- Start-button gate: staged ready AND printer idle ----
def printer_idle(printer,cleared=None,now=None):
    """(idle, reason, message) from the printer's cached attrs -- the
    same idle definition engine.check() enforces, minus the ACE checks
    (those stay a press-time preflight). Local attr reads only, no cloud
    call, so this is cheap enough for coordinator/entity listeners and
    the 15 s tick. Busy/paused are tested before is_available: on the
    real printer is_available is False while printing, so the other
    order would call every print merely 'unavailable'. Fail closed:
    anything unknown or broken is not idle.

    v1.5.0: after the offline check, zombie.assess() runs first:
    stale -> (False,'stale_downloading'), resurrected -> (False,
    'zombie_resurrected'), cleared -> (True,'zombie_cleared',warning):
    the ONLY case where an in-progress job reads as idle. Offline stays
    first: a cached in-progress record on an offline printer is
    reported as offline, not as a resurrection."""
    if printer is None:
        return (False,'printer_not_found','Kobra 3 V2 printer not found in '
                'Anycubic Cloud — Start is unavailable.')
    try:
        if not printer.printer_online:
            return (False,'printer_offline','Printer appears offline — '
                    'Start is unavailable.')
        zombie=assess(printer,cleared,now)
        if zombie['kind']=='stale':
            return (False,'stale_downloading',zombie['message'])
        if zombie['kind']=='resurrected':
            return (False,'zombie_resurrected',zombie['message'])
        if zombie['kind']=='cleared':
            return (True,'zombie_cleared',zombie['message'])
        if printer.latest_project_print_is_paused:
            return (False,'printer_busy','Printer is paused on another '
                    'job — Start is unavailable until it is idle.')
        if printer.is_busy or printer.latest_project_print_in_progress:
            return (False,'printer_busy','Printer is printing another '
                    'job — Start is unavailable until it is idle.')
        if not printer.is_available:
            return (False,'printer_unavailable','Printer appears '
                    'unavailable — Start is unavailable.')
    except Exception:
        return (False,'printer_unknown','Printer state unknown — '
                'Start is unavailable.')
    return (True,None,None)

def status_color(state,reason,printer_idle,printer_reason,available):
    """Dashboard colour. Precedence: red zombie alarm > red
    blocked/uncertain (needs attention) > amber in-progress/printing >
    red stale job > amber cleared-zombie caution (idle/staged, even
    when Start is available) > green ready/accepted > red
    staged-but-cannot-start (offline/unavailable/unknown) > amber
    already-submitted caution > grey idle/no job/declined/checking.
    printer_reason 'printer_busy' covers printing and paused. The
    lovelace markdown template mirrors this mapping as a fallback when
    the sensor's color attribute is absent (pre-v1.4.0 deploy).

    v1.5.0: a stale job is red in every non-running state, idle
    included: unlike a real print it never finishes by itself, so it
    needs an admin action (check printer, clear_zombie_job) -- amber
    ("wait") would be wrong. A cleared zombie is amber, never green:
    Start may be available but the printer needs watching."""
    if printer_reason=='zombie_resurrected':return 'red'
    if state in ('blocked','uncertain'):return 'red'
    if state in IN_PROGRESS or printer_reason=='printer_busy':return 'amber'
    if printer_reason=='stale_downloading':return 'red'
    if printer_reason=='zombie_cleared' and state in ('idle','staged'):
        return 'amber'
    if available or state in ('accepted','accepted_verified'):return 'green'
    if state=='staged' and printer_reason in (
            'printer_offline','printer_unavailable','printer_not_found',
            'printer_unknown'):
        return 'red'
    if state=='already_submitted':return 'amber'
    return 'grey'

def display_label(state,printer_reason,printer_message,available):
    """Human header label for the dashboard. The raw sensor state is
    about the staged-print lifecycle ('idle' = nothing staged), which
    read as 'Idle — Printer is printing…' while a job ran (the operator,
    2026-12-17): when the printer is busy the label must say
    Printing/Paused, whatever the staged state. Precedence mirrors
    status_color: blocked/uncertain first, then the in-progress
    phases, then printing/paused, then ready/accepted, else the
    staged/idle/offline wording. printer_reason 'printer_busy' covers
    both printing and paused; printer_message (our own string from
    printer_idle()) distinguishes them.

    v1.5.0: 'Zombie alarm' overrides everything (a cleared stale job
    came alive); a stale job reads 'Stale job', never 'Printing'."""
    if printer_reason=='zombie_resurrected':return 'Zombie alarm'
    if state=='blocked':return 'Blocked'
    if state=='uncertain':return 'Uncertain'
    if state in IN_PROGRESS:return state.title()
    if printer_reason=='printer_busy':
        return ('Paused' if printer_message and 'paused' in printer_message
                else 'Printing')
    if printer_reason=='stale_downloading':return 'Stale job'
    if available:return 'Ready'
    if state in ('accepted','accepted_verified'):return 'Accepted'
    if state=='already_submitted':return 'Already submitted'
    if state=='staged':return 'Staged'
    if state=='declined':return 'Declined'
    if printer_reason=='printer_offline':return 'Offline'
    return 'Idle'

def gate_info(status,now=None):
    """Start availability + colour + gate-adjusted display
    message/reason for the sensor and button attributes. Available
    only for a fresh staged print (ready reason, inside its window)
    with the printer known idle; printing/sending/verifying/preflight,
    no staged, expired, blocked and final states are all unavailable,
    and the message says why."""
    now=time.time() if now is None else now
    expired=isinstance(status.expires_at,(int,float)) and now>=status.expires_at
    available=(status.state=='staged' and status.reason in READY_REASONS
               and bool(status.request_id) and not expired
               and status.printer_idle is True)
    message,reason=status.message,status.reason
    if status.state=='staged' and not available:
        amount=(f'{status.grams:g} g PLA, '
                if isinstance(status.grams,(int,float)) else '')
        staged=f'Staged print ready: {amount}ACE slot {status.slot}.'
        if expired:
            message,reason=expired_message(),'staged_expired'
        elif status.printer_idle is None:
            message=staged+' Checking the printer…'
        elif status.printer_reason=='printer_busy':
            message=(staged+' Printer is printing/paused on another job — '
                     'Start is unavailable until it is idle.')
            reason='printer_busy'
        else:
            detail=status.printer_message or 'Printer is not idle — Start is unavailable.'
            message=f'{staged} {detail}'
            reason=status.printer_reason or reason
    elif status.state=='blocked' and status.reason in RECOVERABLE_BLOCKED \
            and status.printer_idle is False and status.printer_message:
        # Say the current cause, not just the press-time refusal.
        message=(status.printer_message+' No order was sent; Start '
                 'becomes available again if the printer is idle inside '
                 'the staged window.')
        reason=status.printer_reason or reason
    elif status.state=='idle' and status.printer_reason=='printer_busy':
        message=('Printer is printing. '+status.message)
    elif status.state=='idle' and status.printer_reason=='stale_downloading' \
            and status.printer_message:
        # Not 'Printer is printing.': name the stale job + clear route.
        message=status.printer_message+' '+status.message
        reason='stale_downloading'
    if available and status.printer_reason=='zombie_cleared' \
            and status.printer_message:
        message=f'{message} {status.printer_message}'
    elif status.state=='idle' and status.printer_reason=='zombie_cleared' \
            and status.printer_message:
        message=f'{message} {status.printer_message}'
    if status.printer_reason=='zombie_resurrected':
        # Alarm overrides whatever the staged state (idle too). The
        # stored status.message is untouched underneath.
        message=status.printer_message or ('ALARM: a cleared stale job '
                                           'shows signs of life. Start '
                                           'print is blocked.')
        reason='zombie_resurrected'
    return dict(available=available,
                color=status_color(status.state,status.reason,
                                   status.printer_idle,status.printer_reason,
                                   available),
                message=message,reason=reason,
                display_label=display_label(status.state,
                                            status.printer_reason,
                                            status.printer_message,
                                            available),
                printer_idle=status.printer_idle,
                printer_reason=status.printer_reason)

def start_available(status,now=None):
    return gate_info(status,now=now)['available']

def _fields(req,grams):
    return dict(slot=req['slot'],grams=grams,plate_id=req['plate_id'],
                request_id=req['request_id'],staged_at=req['created'],
                expires_at=req['created']+600)

def classify_consumed(receipt_status,plate_id,sent_at=None):
    """Plate already claimed: what a repeat Start press must be told.
    Returns (state,reason,message). Never a path back to sending."""
    if receipt_status in ('accepted_verified','accepted'):
        return ('already_submitted','already_submitted',
                already_submitted_message(plate_id,sent_at))
    if receipt_status=='declined':
        return ('declined','declined',declined_message())
    if receipt_status=='uncertain':
        return ('uncertain','already_uncertain',uncertain_message(plate_id))
    if receipt_status in ('submitting','sent'):
        return ('uncertain','consumed_unfinished',
                f'A previous submission for job ForgeMind_{plate_id} did not '
                'finish cleanly. Check the printer and Anycubic Cloud. '
                'Do not press again.')
    return ('uncertain','consumed_unknown',
            f'Job ForgeMind_{plate_id} was already consumed but its outcome '
            'is unknown. Check the printer and Anycubic Cloud. '
            'Do not press again.')

def classify_printer(printer,slot,cleared=None,now=None):
    """Explain a failed engine.check() from the printer's current attrs.

    Diagnostic only: engine.check() remains the authority (it also checks
    the ACE mapping, which this cannot). Returns (reason,message) or None
    when nothing here explains the failure. Attrs come from check()'s own
    cloud update, so a busy/offline reading is fresh unless that update
    itself failed, hence 'appears' in the wording.

    v1.5.0: zombie kinds come right after the offline check and before
    the is_available/paused/busy checks, so a stale job (available=True)
    and a resurrected one (possibly unavailable/busy/paused) get their
    own reason. A cleared zombie explains nothing: fall through to the
    ACE checks (skipping the in-progress check it would otherwise trip).
    """
    try:
        if not printer.printer_online:
            return ('printer_offline','Printer appears offline. No order sent; '
                    'check the printer, then press Start again.')
        zombie=assess(printer,cleared,now)
        if zombie['kind']=='stale':
            return ('stale_downloading',zombie['message']+' No order sent.')
        if zombie['kind']=='resurrected':
            return ('zombie_resurrected',zombie['message']+' No order sent.')
        if zombie['kind']=='cleared':
            pass  # the in-progress record is the cleared zombie: ACE next
        elif not printer.is_available:
            return ('printer_unavailable','Printer appears unavailable. No order '
                    'sent; check the printer, then press Start again.')
        elif printer.latest_project_print_is_paused:
            return ('printer_busy','Printer appears paused on another job. '
                    'No order sent.')
        elif printer.is_busy or printer.latest_project_print_in_progress:
            return ('printer_busy','Printer appears busy with another job. '
                    'No order sent.')
        if printer.connected_ace_units!=1:
            return ('ace_check_failed',
                    f'ACE check failed: {printer.connected_ace_units} ACE '
                    'unit(s) connected, expected 1. No order sent.')
        ace=printer.primary_multi_color_box
        if ace is None or ace.box_id!=0 or len(ace.slots)!=4:
            return ('ace_check_failed','ACE check failed: unexpected ACE '
                    'layout. No order sent.')
        spool=ace.slots[slot-1]
        if not spool.spool_present:
            return ('ace_slot_empty',f'ACE slot {slot} appears empty. '
                    'No order sent; load PLA, then press Start again.')
        if spool.edit_status not in (0,1):
            return ('ace_slot_not_ready',f'ACE slot {slot} is not ready '
                    f'(spool status {spool.edit_status}). No order sent.')
        material=spool.material_type
        if not isinstance(material,str) or material.upper()!='PLA':
            return ('ace_material',f'ACE slot {slot} does not appear to hold '
                    f'PLA (shows {material!r}). No order sent.')
    except Exception:
        return ('printer_check_failed','Printer/ACE check failed. No order '
                'sent; check the printer and ACE, then press Start again.')
    return None

def _read_json(path,limit=2048):
    if path.is_symlink() or path.stat().st_size>limit:raise ValueError('odd file')
    data=json.loads(path.read_bytes())
    if not isinstance(data,dict):raise ValueError('not an object')
    return data

def _valid_request(r):
    return (isinstance(r.get('request_id'),str)
            and re.fullmatch('[0-9a-f]{32}',r['request_id'])
            and isinstance(r.get('plate_id'),str)
            and re.fullmatch('[0-9a-f]{32}',r['plate_id'])
            and type(r.get('slot')) is int and 1<=r['slot']<=4
            and isinstance(r.get('created'),(int,float))
            and not isinstance(r['created'],bool)
            and isinstance(r.get('toolpath_sha256'),str)
            and re.fullmatch('[0-9a-f]{64}',r['toolpath_sha256']))

def consumed_info(base,req):
    """(consumed, receipt_status, sent_at) for one request. Fail closed:
    any marker presence counts as consumed; a mismatched marker/receipt
    yields receipt_status None, which classify_consumed calls uncertain."""
    marker=Path(base)/'forgemind_consumed'/req['plate_id']
    # lexists, not exists: a dangling symlink is still a marker present
    # (exists() follows the link and would report it absent). Fail closed.
    if not os.path.lexists(marker):return (False,None,None)
    try:
        if marker.is_symlink() or marker.read_text().strip()!=req['request_id']:
            return (True,None,None)
    except Exception:
        return (True,None,None)
    try:
        receipt=_read_json(Path(base)/'forgemind_receipts'/(req['request_id']+'.json'))
        if receipt.get('request_id')!=req['request_id'] \
                or receipt.get('plate_id')!=req['plate_id']:
            return (True,None,None)
    except Exception:
        return (True,None,None)
    sent_at=receipt.get('sent_at')
    if not isinstance(sent_at,(int,float)) or isinstance(sent_at,bool):
        sent_at=receipt.get('at')
    return (True,receipt.get('status'),sent_at)

def _requests(base):
    out=[]
    try:paths=list((Path(base)/'forgemind_requests').glob('*.json'))
    except Exception:return out
    for path in paths:
        try:
            r=_read_json(path)
            if _valid_request(r) and path.stem==r['request_id']:out.append(r)
        except Exception:continue
    return out

def _info(base,req):
    consumed,receipt_status,sent_at=consumed_info(base,req)
    return dict(request=req,
                code=req['request_id'][:12]+'-'+req['toolpath_sha256'][:12],
                slot=req['slot'],consumed=consumed,
                receipt_status=receipt_status,sent_at=sent_at)

def scan_latest(base,started,now=None):
    """Newest staged request inside its window (created>=HA start, age<600,
    matching engine.validate_time), with consumed/receipt info, or None.
    A consumed newest request is returned as-is: Start must report
    already_submitted for it, never fall through to an older request."""
    now=time.time() if now is None else now
    fresh=[r for r in _requests(base)
           if r['created']>=started and 0<=now-r['created']<600]
    if not fresh:return None
    return _info(base,max(fresh,key=lambda r:(r['created'],r['request_id'])))

def find_by_code(base,code,slot):
    """Request matching a service confirmation code, any age, or None.
    Used only to explain a bundle() refusal distinctly."""
    if not isinstance(code,str) or type(slot) is not int:return None
    prefix,_,checksum=code.partition('-')
    for r in _requests(base):
        if r['request_id'].startswith(prefix) and r['slot']==slot \
                and r['toolpath_sha256'].startswith(checksum):
            return _info(base,r)
    return None

def apply_tick(status,latest,grams_by_rid,now=None):
    """One 15 s notify tick's status transition. Returns the action taken:
    'staged' | 'refresh' | 'expire' | 'consumed' | None.

    Rules: never clobber an in-progress phase; a fresh unconsumed request
    different from the one the status describes becomes 'staged' (this is
    how a final accepted_verified yields to the next staged print, and how
    a print staged during sending surfaces afterwards); the same request
    keeps its blocked/final/declined verdict; a staged request whose
    window lapses unconsumed goes idle with the expired message.
    """
    now=time.time() if now is None else now
    if status.state in IN_PROGRESS:return None
    if latest is not None and not latest['consumed']:
        req=latest['request']
        if status.request_id!=req['request_id'] or status.state=='idle':
            grams=grams_by_rid.get(req['request_id'])
            status.set('staged',staged_message(grams,req['slot']),'staged',
                       now=now,**_fields(req,grams))
            return 'staged'
        if status.state=='staged':
            status.touch(now=now)
            return 'refresh'
        return None  # same request: keep blocked/final/declined verdict
    if status.state=='staged':
        if latest is not None and latest['consumed'] \
                and latest['request']['request_id']==status.request_id:
            state,reason,message=classify_consumed(
                latest['receipt_status'],latest['request']['plate_id'],
                latest['sent_at'])
            status.set(state,message,reason,now=now)
            return 'consumed'
        if status.expires_at is not None and now>=status.expires_at:
            status.set('idle',expired_message(),'staged_expired',slot=None,
                       grams=None,plate_id=None,request_id=None,
                       staged_at=None,expires_at=None,now=now)
            return 'expire'
        status.touch(now=now)
        return 'refresh'
    if status.state=='blocked' and isinstance(status.expires_at,(int,float)) \
            and now>=status.expires_at:
        # A blocked staged print whose window lapses (e.g. the printer
        # stayed busy) must not sit at 'blocked' forever with Start
        # greyed and no explanation: it expired, ask for a re-stage.
        # (A still-fresh same request cannot reach here: scan_latest
        # only returns it inside its window, and that branch above
        # keeps the blocked verdict.)
        status.set('idle',expired_message(),'staged_expired',slot=None,
                   grams=None,plate_id=None,request_id=None,
                   staged_at=None,expires_at=None,now=now)
        return 'expire'
    return None
