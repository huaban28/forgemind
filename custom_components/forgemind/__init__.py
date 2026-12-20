"""The operator's local Home Assistant approval gate. No network listener.

v1.3.0 (2026-12-17): ONE dashboard button, 'Start print (bed clear)'
(button.forgemind_start_print), replaces the Preflight/Confirm pair
that gave no obvious feedback. The press itself is The operator's bed-clear/START
attestation, exactly as the old Confirm press was; the dashboard card
label says so. Internally, in one lock acquisition: admin check, newest
staged request (<10 min, created>=HA start), preflight check
(printer/ACE), version pin, claim, transmit once, verify, final receipt.
That preflight is seconds before the send, fresher than the old
two-minute preflight window. A status sensor
(sensor.forgemind_status, see state.py) flips live through
preflight/sending/verifying/final, and every refusal carries a distinct
state/reason/message -- no generic 'Blocked'. Pressing Start again after
a successful send reports already_submitted and never re-sends.

The preflight/decline/confirm_print services keep their exact semantics
for API compatibility (confirm still requires a preflight passed within
120 s plus bed_clear/start); they also update the status sensor.

Step 1 (2026-12-17): confirm_print refuses unless the installed
anycubic_cloud is the pinned version (checked before claim). After the
single send it writes receipt 'sent' (file_id/msgid/sent_at), then verifies
inline, still holding the lock, for at most 90 s, and writes one final
receipt: accepted_verified / accepted / uncertain. 'uncertain' is never
retried automatically.

Fix round (Codex review, 2026-12-17): claim is flagged attempted before
dispatch and shielded, so cancellation during the executor claim settles
the thread and reconciles the marker before reporting; post-claim
HomeAssistantError routes through uncertain handling; receipt writes are
synchronous in the event loop (small JSON + fsync, as the cancelled
handler already did) so no executor receipt job can overwrite an
uncertain/final receipt after cancellation -- cancellation is only
delivered at await points, which serializes receipt transitions.

Fix round 2 (Codex re-review, 2026-12-17): reconciling a settled claim
inspects its actual result. FileExistsError means the marker pre-existed
(another submission claimed the plate, possibly still submitting/sent):
that marker is never treated as ours, no receipt is written, and the
existing submission is classified (already_submitted / in-progress /
uncertain) instead -- on the cancellation path too, for start and
decline alike. The periodic tick also captures the status generation
before scanning and discards a scan whose generation moved, so a stale
scan cannot overwrite a status published after the scan started.

Fix round 3 (Codex final review, 2026-12-17): only claim() returning
success proves marker ownership. A failed claim with a marker present
is ambiguous even when the marker contains our request_id and no
receipt exists yet (a competing same-request submission may have
created the marker and paused before its 'submitting' receipt), so it
is treated as foreign: no uncertain/declined receipt is written, the
existing consumption is classified (already_submitted /
consumed_unknown / ...), and nothing is sent; the marker still blocks
any re-send. Likewise, old-style preflight re-checks the consumed
marker and on-disk receipt synchronously before recording a passed
preflight: if the marker exists or the receipt is
submitting/sent/final/uncertain/declined (or unreadable/unknown), it
records no passed preflight and reports the
already-submitted/blocked outcome distinctly. The same-process lock
already serializes perform()/start_print(); these guards fail closed
for cross-process and otherwise ambiguous cases.

Fix round 4 (Codex review, 2026-12-17): preflight no longer writes a
'preflight_ok' receipt at all. That check-then-write was not atomic
across processes, and no reader depended on it: the in-memory passed
dict (confirm gate) and the status sensor (reason 'preflight_ok')
carry the outcome. The synchronous marker/receipt guard above is kept
before recording passed, so a consumed/protected receipt still
refuses distinctly with no passed entry; a legacy 'preflight_ok'
receipt from an older version is tolerated untouched (it is not a
protected outcome, and claim's create-exclusive marker still gates
any send). The receipt file is now written only by the claim
('submitting'), send ('sent'), final, and decline/handler paths.

v1.4.0 (2026-12-17): Start button greyed unless staged-ready AND printer
idle (see state.gate_info). refresh_gate() reads the cached printer
attrs (local, no cloud call) into the shared Status snapshot; it runs
at setup, on every 15 s tick, after every action, and live on Anycubic
coordinator updates and printer binary_sensor state changes
(is_busy/job_in_progress/job_is_paused/printer_online/is_available,
discovered via the entity registry; registration is retried on each
tick until found, so a late-loading anycubic_cloud still wires up).
Listeners live for the HA lifetime, like the tick: this YAML
integration has no unload. A transiently blocked staged print returns
to 'staged' when the cause clears inside its window. No safety gate
changed: a press still re-runs admin/scan/bundle/preflight/pin/claim.

v1.5.0 (2026-12-20, stale-job incident): a cloud job sat in
Anycubic Cloud at downloading 0% for 40+ min with heaters off on an idle,
available printer (cancel x3 + power cycle did not clear it) and v1.4.x
blocked Start with printer_busy forever. zombie.assess() now names such
a job 'stale' (downloading/checking, 0%, >=10 min old, heater targets
0, printer online/available/not busy/not paused -- all required, any
unknown => not stale). Stale still blocks Start, red 'Stale job', and
NEVER auto-clears. New admin-only service clear_zombie_job (job_name =
the exact stale job name, confirm = CLEAR; same admin rule and lock as
the print services) re-reads the printer from the cloud at press time,
requires assess()=='stale' for that exact name, and atomically writes
forgemind_receipts/zombie_cleared.json (name + project id +
created_timestamp). It sends NO cloud order (no cancel/delete/start).
The marker is loaded at setup, re-read on every 15 s tick (so a marker
written before an HA restart, or externally, is honoured; corrupt =>
no clear) and used as data only by refresh_gate/check/transmit/verify/
classify_printer: the printer reads idle only while that exact job
stays inert; if it shows any sign of life the gate raises a red
'Zombie alarm' and Start stays blocked.
"""
import asyncio,time,json,logging,os
from pathlib import Path
import voluptuous as vol
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import discovery
from homeassistant.exceptions import HomeAssistantError
from homeassistant.components import persistent_notification as pn
from homeassistant.helpers.event import (async_track_time_interval,
                                         async_track_state_change_event)
from datetime import timedelta
from .engine import require,bundle,receipt,claim,check,transmit,validate_time,verify,pinned_version,PIN
from .zombie import assess,make_marker,read_cleared,write_cleared
from .state import (Status,apply_tick,classify_consumed,classify_printer,
                    printer_idle,ACE_BLOCKED,
                    scan_latest,find_by_code,consumed_info,IN_PROGRESS,
                    preflight_message,sending_message,verifying_message,
                    in_progress_message,no_staged_message,expired_message,
                    admin_message,version_message,uncertain_message)

_LOGGER=logging.getLogger(__name__)
DOMAIN='forgemind'
CODE=vol.Match(r'^[0-9a-f]{12}-[0-9a-f]{12}$')
COMMON={vol.Required('confirmation'):CODE,vol.Required('slot'):vol.All(vol.In([1,2,3,4]),vol.Coerce(int))}
DONE={'accepted_verified':'The printer shows job ForgeMind_{pid}. Watch the first layer before leaving it.',
      'accepted':'Anycubic acknowledged the order (msgid {msgid}) but the job was not visible on the printer within 90 s. Verify the actual job on the printer before leaving it. Do not resend.'}
KEEP=object()

class _Blocked(Exception):
    """Refusal before anything was sent, with its sensor state/reason.
    clear=True also drops stale staged fields from the sensor."""
    def __init__(self,message,state='blocked',reason='blocked',clear=False):
        super().__init__(message)
        self.message=message;self.state=state;self.reason=reason;self.clear=clear

async def async_setup(hass,config):
    base=Path(hass.config.path(''))
    lock=asyncio.Lock()
    started=time.time()
    announced=set()
    passed={}
    status=Status()
    grams_by_rid={}
    # Admin-cleared stale job marker (data only; None = nothing cleared).
    # version guards the tick reload against racing a fresh clear.
    zombie={'marker':None,'version':0}
    # Read once: the loaded integration code only changes on HA restart.
    pinned,installed=await hass.async_add_executor_job(pinned_version,base/'custom_components'/'anycubic_cloud'/'manifest.json')
    def marker():
        p=base/'forgemind_receipts'/'bridge.json'
        p.write_text(json.dumps({'started':started}))
        p.chmod(0o644)
    await hass.async_add_executor_job(marker)
    try:
        zombie['marker']=await hass.async_add_executor_job(read_cleared,base)
    except Exception:
        zombie['marker']=None  # fail closed: no clear
    async def reload_cleared():
        # Re-read the marker (executor); refresh the gate only on change.
        # A clear that lands while this read is in flight wins.
        version=zombie['version']
        try:marker=await hass.async_add_executor_job(read_cleared,base)
        except Exception:marker=None
        if version!=zombie['version'] or marker==zombie['marker']:return
        zombie['marker']=marker;zombie['version']+=1
        refresh_gate()
    def show(state,message,reason,req=None,grams=KEEP,clear=False):
        fields={}
        if clear:
            fields=dict(slot=None,grams=None,plate_id=None,request_id=None,
                        staged_at=None,expires_at=None)
        elif req is not None:
            fields=dict(slot=req['slot'],plate_id=req['plate_id'],
                        request_id=req['request_id'],staged_at=req['created'],
                        expires_at=req['created']+600)
        if grams is not KEEP:fields['grams']=grams
        status.set(state,message,reason,**fields)
    def pending():
        out=[]
        for path in (base/'forgemind_requests').glob('*.json'):
            try:
                if path.is_symlink() or path.stat().st_size>2048:continue
                r=json.loads(path.read_bytes())
                if r['created']<started or time.time()-r['created']>600:continue
                code=r['request_id'][:12]+'-'+r['toolpath_sha256'][:12]
                if code in announced:continue
                req,_,grams=bundle(base,code,r['slot'])
                out.append((code,req,grams))
            except Exception:continue
        return out
    def tick_scan():
        return pending(),scan_latest(base,started)
    def latest():
        # Newest staged request still inside its ten-minute window.
        best=None
        for path in (base/'forgemind_requests').glob('*.json'):
            try:
                if path.is_symlink() or path.stat().st_size>2048:continue
                r=json.loads(path.read_bytes())
                if r['created']<started or time.time()-r['created']>600:continue
                if best is None or r['created']>best['created']:best=r
            except Exception:continue
        require(best is not None)
        code=best['request_id'][:12]+'-'+best['toolpath_sha256'][:12]
        return code,best['slot']
    async def notify(_):
        await reload_cleared()
        generation=status.generation
        fresh,latest_info=await hass.async_add_executor_job(tick_scan)
        if status.generation!=generation:
            # Stale scan: an action (or a newer tick) published a status
            # after this scan started. Discard the snapshot entirely --
            # no notification, pruning or apply_tick from old data; the
            # next tick rescans and publishes fresh state. The printer
            # gate is not scan data, so still refresh it (it never
            # clobbers an in-progress/final status).
            ensure_gate_listeners();refresh_gate()
            return
        for code,req,grams in fresh:
            grams_by_rid[req['request_id']]=grams
            if code in announced:continue
            announced.add(code)
            pid=req['plate_id']
            pn.async_create(hass,
               f""
               f"Kobra 3 V2 · PLA · {grams:g} g · ACE slot {req['slot']}\n\n"
               f"Plate {pid}\n\nToolpath SHA-256 {req['toolpath_sha256']}\n\n"
               f"Check the bed is clear, then tap Start print (bed clear) on the dashboard: that one press confirms the bed is clear and starts the print (preflight runs automatically). Watch the ForgeMind Status sensor. Expires ten minutes after staging. (Developer tools → Actions also works; code `{code}`.)",
               title='ForgeMind · Review requested',notification_id='forgemind_'+pid)
        keep={status.request_id}
        if latest_info is not None:
            keep.add(latest_info['request']['request_id'])
        for rid in list(grams_by_rid):
            if rid not in keep:grams_by_rid.pop(rid,None)
        apply_tick(status,latest_info,grams_by_rid)
        # After apply_tick, so a just-staged/just-expired print gets its
        # gate message/availability in the same tick, and a blocked
        # print whose cause cleared recovers (or expires first above).
        ensure_gate_listeners();refresh_gate()
    async_track_time_interval(hass,notify,timedelta(seconds=15))
    def target():
        registry=dr.async_get(hass)
        targets=[]
        for entry in hass.config_entries.async_entries('anycubic_cloud'):
            co=getattr(entry,'runtime_data',None)
            if not co:continue
            for dev in dr.async_entries_for_config_entry(registry,entry.entry_id):
                if dev.model=='Anycubic Kobra 3 V2':
                    printer=co.get_printer_for_device_id(dev.id)
                    if printer is not None:targets.append(printer)
        require(len(targets)==1)
        return targets[0]
    @callback
    def refresh_gate(*_args):
        # Sync the Start-button gate snapshot from the cached printer
        # attrs (local reads, no cloud call). Any failure to resolve
        # exactly one Kobra fails closed: not idle, Start greyed, the
        # sensor message says why. Called at setup, each tick, after
        # each action, and live from the listeners below.
        try:
            printer=target()
        except Exception:
            idle,reason,message=printer_idle(None)
            status.apply_printer_gate(idle,reason,message)
            return
        cleared=zombie['marker']
        idle,reason,message=printer_idle(printer,cleared)
        ace_ok=None
        if status.state=='blocked' and status.reason in ACE_BLOCKED \
                and status.slot:
            # Only an ACE-blocked recovery needs the slot re-checked;
            # initial availability is staged+idle, ACE stays a
            # press-time preflight (cached ACE attrs may lag the cloud).
            try:ace_ok=classify_printer(printer,status.slot,cleared) is None
            except Exception:ace_ok=False
        status.apply_printer_gate(idle,reason,message,ace_ok=ace_ok)
    gate_listeners={'coordinators':set(),'entities':()}
    def ensure_gate_listeners():
        # Live gate updates when the printer becomes busy/idle between
        # ticks. Two independent routes, either sufficient, both
        # guarded so a missing/late anycubic_cloud never breaks setup
        # (the tick retries registration and refreshes regardless):
        # 1. the Anycubic coordinator's update listener (same
        #    runtime_data coupling target() already relies on);
        # 2. state changes of its printer binary_sensors, discovered
        #    by platform+unique_id suffix so no entity_id is hardcoded.
        try:
            entries=hass.config_entries.async_entries('anycubic_cloud')
        except Exception:
            entries=[]
        for entry in entries:
            coordinator=getattr(entry,'runtime_data',None)
            key=getattr(entry,'entry_id',None)
            if coordinator is None or key in gate_listeners['coordinators']:
                continue
            add=getattr(coordinator,'async_add_listener',None)
            if not callable(add):continue
            try:add(refresh_gate)
            except Exception:
                _LOGGER.exception('ForgeMind: coordinator gate '
                                  'listener registration failed')
                continue
            gate_listeners['coordinators'].add(key)
        if gate_listeners['entities']:return
        keys={'is_busy','job_in_progress','job_is_paused',
              'printer_online','is_available'}
        try:
            registry=er.async_get(hass)
            entity_ids=sorted(
                entry.entity_id for entry in registry.entities.values()
                if entry.platform=='anycubic_cloud'
                and entry.domain=='binary_sensor'
                and not entry.disabled_by
                and (entry.unique_id or '').rsplit('-',1)[-1] in keys)
        except Exception:
            entity_ids=[]
        if not entity_ids:return
        try:
            async_track_state_change_event(hass,entity_ids,refresh_gate)
        except Exception:
            _LOGGER.exception('ForgeMind: printer entity gate '
                              'listener registration failed')
            return
        gate_listeners['entities']=tuple(entity_ids)
    async def require_admin(user_id,parent_id):
        user=await hass.auth.async_get_user(user_id) if user_id and not parent_id else None
        if not user or not user.is_admin or user.system_generated or not user.is_active:
            raise HomeAssistantError(admin_message())
    def busy_error():
        phase=status.state if status.state in IN_PROGRESS else 'another ForgeMind action'
        return HomeAssistantError(in_progress_message(phase))
    async def execute(service,confirmation,slot,bed_clear=None,start=None):
        # Admin check and lock acquisition are the caller's job; the whole
        # sequence below runs under that one lock acquisition.
        req=None;grams=None;consumed=False;final=False;phase='bundle'
        scan_rid=None;sent=None
        # claim_attempted is set BEFORE the claim job is dispatched: an
        # executor thread cannot be cancelled, so from dispatch until the
        # job settles the outcome is consumed-unknown, never 'nothing sent'.
        # consumed means claim() returned success, the only proof the
        # marker was created by THIS claim; claim_foreign means a
        # marker exists without that proof (another submission's, or
        # ambiguous) and its receipt must never be written by us.
        claim_attempted=False;claim_task=None;claim_foreign=False
        def grams_arg():
            # Preserve known grams for the same request; never carry a
            # previous plate's grams onto a different request's status.
            if grams is not None:return grams
            if req is None or status.request_id==req['request_id']:return KEEP
            return None
        def marker_exists():
            # lexists: a dangling symlink marker still counts as consumed.
            return req is not None and os.path.lexists(
                base/'forgemind_consumed'/req['plate_id'])
        def reconcile_claim(exc):
            """Classify a SETTLED claim job; exc is its exception or None
            on success. Returns 'owned' | 'foreign' | 'absent' and sets
            consumed / claim_attempted / claim_foreign accordingly.
            Shared by dispatch_claim and the cancellation handler, which
            must inspect the settled result instead of guessing from
            marker existence alone (fix round 2 blocker).

            Only claim() returning success proves ownership (fix round
            3). Any failure with a marker present is ambiguous -- even
            a marker containing our request_id with no receipt yet,
            which a competing same-request submission paused before
            its 'submitting' write would also produce -- so it is
            treated as foreign: no receipt is written for it, the
            existing consumption is classified, and nothing is sent.
            The marker itself still blocks any re-send. No marker at
            all means the claim genuinely failed before consuming."""
            nonlocal consumed,claim_attempted,claim_foreign
            if exc is None:
                # open('x') + 'submitting' receipt succeeded: marker is
                # unambiguously created by this claim.
                consumed=True
                return 'owned'
            if isinstance(exc,FileExistsError) or marker_exists():
                # Marker pre-existed, or appeared while this claim
                # failed (possibly our own marker whose 'submitting'
                # write then failed -- indistinguishable from a
                # competitor's, so fail closed as foreign either way).
                claim_attempted=False;claim_foreign=True
                return 'foreign'
            # Failed before consuming (e.g. validate_time), no marker:
            # genuinely not consumed, retry allowed.
            claim_attempted=False
            return 'absent'
        def receipt_on_disk():
            """(exists,status,sent_at) for this request's receipt file,
            read synchronously. An unreadable/mismatched/odd receipt
            exists with status None (fail closed at the caller). Only
            an absent receipt or a legacy 'preflight_ok' (written by
            an older version; preflight itself writes no receipt,
            fix round 4) lets preflight record a passed entry; any
            other receipt is protected and refuses distinctly."""
            path=base/'forgemind_receipts'/(req['request_id']+'.json')
            if not os.path.lexists(path):return (False,None,None)
            try:
                if path.is_symlink() or path.stat().st_size>8192:
                    return (True,None,None)
                data=json.loads(path.read_bytes())
                if not isinstance(data,dict) \
                        or data.get('request_id')!=req['request_id'] \
                        or data.get('plate_id')!=req['plate_id']:
                    return (True,None,None)
            except Exception:
                return (True,None,None)
            sent_at=data.get('sent_at')
            if not isinstance(sent_at,(int,float)) \
                    or isinstance(sent_at,bool):
                sent_at=data.get('at')
            return (True,data.get('status'),sent_at)
        def existing_final():
            """(state,reason,message) if the on-disk receipt is already a
            final outcome that must never be regressed to 'uncertain'
            (e.g. a raced-in completed submission), else None."""
            if not marker_exists():return None
            _,receipt_status,sent_at=consumed_info(base,req)
            if receipt_status in ('accepted_verified','accepted',
                                  'declined','uncertain'):
                return classify_consumed(receipt_status,req['plate_id'],sent_at)
            return None
        def write_uncertain(reason):
            # Guarded, synchronous: a failed receipt write must never
            # prevent the sensor update or mask the real error. Carries
            # file_id/msgid/sent_at when the send already returned them,
            # so overwriting a 'sent' receipt loses no metadata.
            extra=dict(reason=reason)
            if sent:extra.update(sent)
            try:receipt(base,req,'uncertain',**extra)
            except Exception:
                _LOGGER.exception('ForgeMind: uncertain receipt write '
                                  'failed for plate %s',req['plate_id'])
        def show_uncertain(reason):
            show('uncertain',uncertain_message(req['plate_id']),reason,
                 req=req,grams=grams)
        def consumed_outcome(receipt_reason,status_reason='uncertain'):
            """Post-claim failure/cancel: record + show the honest outcome
            and return the error message to raise. Never regresses an
            already-final receipt; a failed receipt write is logged and
            the sensor still updates. Decline never sent anything, so its
            reconciled outcome is 'declined', not 'uncertain'."""
            if claim_foreign:
                # Foreign/ambiguous marker: classify it, write NO
                # receipt (theirs stays byte-identical), never send.
                blocked=consumed_blocked()
                show(blocked.state,blocked.message,blocked.reason,
                     req=req,grams=grams)
                return blocked.message
            fin=existing_final()
            if fin is not None:
                show(fin[0],fin[2],fin[1],req=req,grams=grams)
                return fin[2]
            if service=='decline':
                try:receipt(base,req,'declined',reason=receipt_reason)
                except Exception:
                    _LOGGER.exception('ForgeMind: declined receipt '
                                      'write failed for plate %s',
                                      req['plate_id'])
                show('declined','Staged print declined. Nothing was sent.',
                     'declined',req=req,grams=grams)
                return 'Staged print declined. Nothing was sent.'
            write_uncertain(receipt_reason)
            show_uncertain(status_reason)
            return ('Request consumed. Check the printer and Anycubic '
                    'Cloud. Do not retry automatically.')
        def consumed_blocked():
            # Plate already claimed (or ambiguously consumed): classify,
            # never re-send, never overwrite that submission's receipt.
            _,receipt_status,sent_at=consumed_info(base,req)
            state,reason,message=classify_consumed(
                receipt_status,req['plate_id'],sent_at)
            return _Blocked(message,state=state,reason=reason)
        async def dispatch_claim():
            nonlocal claim_attempted,claim_task
            claim_attempted=True
            claim_task=asyncio.ensure_future(
                hass.async_add_executor_job(claim,base,req))
            try:
                # Shielded: cancelling this press must not cancel the
                # claim job wrapper while its thread may still create
                # the marker; the cancellation handler settles it.
                await asyncio.shield(claim_task)
            except asyncio.CancelledError:
                raise  # attempted stays set; handler settles + reconciles
            except FileExistsError as exc:
                reconcile_claim(exc)  # marker pre-existed; not ours
                raise
            except Exception as exc:
                # Normal failure: the executor job has finished.
                # reconcile_claim decides foreign (a marker is present
                # but this claim did not prove ownership -- including
                # our own marker whose 'submitting' write failed) vs
                # absent (genuinely failed before consuming, retry
                # allowed). Only claim success is ever 'owned'.
                if reconcile_claim(exc)=='foreign':
                    # Report exactly like a raced claim: classify the
                    # existing submission, never overwrite its receipt.
                    raise FileExistsError(
                        'plate already claimed by another submission') from exc
                raise
            reconcile_claim(None)
        try:
            if service=='start':
                # Immediate feedback first (caller already flipped the
                # sensor to preflight), then resolve the staged request.
                phase='scan'
                info=await hass.async_add_executor_job(scan_latest,base,started)
                if info is None:
                    raise _Blocked(no_staged_message(),reason='no_staged',clear=True)
                req=info['request'];confirmation=info['code'];slot=info['slot']
                scan_rid=req['request_id']
                if info['consumed']:
                    state,reason,message=classify_consumed(
                        info['receipt_status'],req['plate_id'],info['sent_at'])
                    raise _Blocked(message,state=state,reason=reason)
            phase='bundle'
            try:
                req,data,grams=await hass.async_add_executor_job(bundle,base,confirmation,slot)
            except Exception:
                # Explain the refusal distinctly; bundle() stays authority.
                info=await hass.async_add_executor_job(find_by_code,base,confirmation,slot)
                if info is not None:
                    req=info['request']
                    if info['consumed']:
                        state,reason,message=classify_consumed(
                            info['receipt_status'],req['plate_id'],info['sent_at'])
                        raise _Blocked(message,state=state,reason=reason) from None
                    if req['created']<started:
                        raise _Blocked('Staged print predates the Home Assistant '
                                       'start. Ask your agent to re-stage.',
                                       reason='staged_before_restart') from None
                    if not 0<=time.time()-req['created']<600:
                        raise _Blocked(expired_message(),reason='staged_expired') from None
                raise _Blocked('Staged print failed validation (code, slot or '
                               'toolpath mismatch). No order sent; ask your agent '
                               'to re-stage.',reason='staged_invalid') from None
            if scan_rid is not None and req['request_id']!=scan_rid:
                raise _Blocked('Staged print changed while checking. No order '
                               'sent; review the status sensor, then press '
                               'Start again.',reason='staged_changed')
            if req['created']<started:
                raise _Blocked('Staged print predates the Home Assistant start. '
                               'Ask your agent to re-stage.',
                               reason='staged_before_restart')
            if service=='decline':
                phase='decline'
                try:
                    await dispatch_claim()
                except FileExistsError:
                    raise consumed_blocked() from None
                except Exception:
                    if not consumed and not 0<=time.time()-req['created']<600:
                        raise _Blocked(expired_message(),
                                       reason='staged_expired') from None
                    raise
                # Synchronous receipt (see module docstring): no executor
                # job can overwrite it after a cancellation.
                receipt(base,req,'declined')
                final=True
                show('declined','Staged print declined. Nothing was sent.',
                     'declined',req=req,grams=grams)
                pn.async_dismiss(hass,'forgemind_'+req['plate_id'])
                return
            phase='target'
            try:
                from anycubic_cloud_api.api.functions import AnycubicStartPrintRequestCloud
            except Exception:
                raise _Blocked('Anycubic Cloud integration is not available. '
                               'No order sent.',reason='integration_unavailable') from None
            try:
                printer=target()
            except Exception:
                raise _Blocked('Kobra 3 V2 printer not found in Anycubic Cloud. '
                               'No order sent.',reason='printer_not_found') from None
            if service in ('preflight','start'):
                phase='check'
                show('preflight',preflight_message(),'preflight',req=req,grams=grams)
                try:
                    async with asyncio.timeout(45):
                        await check(printer,req['slot'],grams,
                                    cleared=zombie['marker'])
                except TimeoutError:
                    raise _Blocked('Printer/ACE check timed out. No order sent; '
                                   'check the printer, then press Start again.',
                                   reason='printer_check_timeout') from None
                except asyncio.CancelledError:
                    raise
                except Exception:
                    explained=classify_printer(printer,req['slot'],
                                               zombie['marker'])
                    if explained is None:
                        explained=('ace_mapping_failed',
                                   'ACE slot mapping check failed. No order sent.')
                    raise _Blocked(explained[1],reason=explained[0]) from None
                if not 0<=time.time()-req['created']<600:
                    raise _Blocked(expired_message(),reason='staged_expired')
                if service=='preflight':
                    # Synchronous guard immediately before recording
                    # passed, with no await between check and record
                    # (fix rounds 3-4): check() awaited the cloud, and
                    # a competing submission may have claimed this
                    # request meanwhile. If the marker exists, or the
                    # on-disk receipt is a protected outcome (anything
                    # but absent / a legacy 'preflight_ok':
                    # submitting/sent/final/uncertain/declined, or
                    # unreadable/unknown), do not record a passed
                    # preflight a later confirm could act on; report
                    # the already-submitted/blocked outcome distinctly.
                    # Preflight writes NO receipt file (fix round 4):
                    # the passed dict + status sensor carry the
                    # outcome, so there is no check-then-write race
                    # left to lose cross-process. Even if a competitor
                    # claims after this guard, confirm's
                    # create-exclusive claim refuses the re-send.
                    receipt_exists,receipt_status,sent_at=receipt_on_disk()
                    marker_present=marker_exists()
                    if marker_present or (receipt_exists
                                          and receipt_status!='preflight_ok'):
                        passed.pop(req['request_id'],None)
                        if marker_present:
                            _,receipt_status,sent_at=consumed_info(base,req)
                        state,reason,message=classify_consumed(
                            receipt_status,req['plate_id'],sent_at)
                        raise _Blocked(message,state=state,reason=reason)
                    passed[req['request_id']]=(printer.id,time.monotonic())
                    show('staged','Preflight passed. Check the bed is clear, '
                         'then press Start print (bed clear).','preflight_ok',
                         req=req,grams=grams)
                    pn.async_create(hass,'Cloud readiness checks passed. No print started. Check bed clearance and PLA, then tap Start print (bed clear).',title='ForgeMind')
                    return
            else:
                require(service=='confirm_print')
                if bed_clear is not True or start!='START':
                    raise _Blocked('Bed-clear/START attestation required. '
                                   'No order sent.',reason='attestation_required')
            # confirm_print (old service) and start (single button) share
            # the send path from here: pin, claim, one send, verify, final.
            if not pinned:
                raise _Blocked(version_message(installed,PIN),reason='version_pin')
            if service=='confirm_print':
                entry=passed.pop(req['request_id'],None)
                if entry is None:
                    raise _Blocked('No successful preflight for this request. '
                                   'Run preflight first, or press Start print '
                                   '(bed clear) to do it in one press.',
                                   reason='preflight_required')
                target_id,checked=entry
                if target_id!=printer.id:
                    raise _Blocked('Printer changed since preflight. Run '
                                   'preflight again.',reason='printer_changed')
                if time.monotonic()-checked>120:
                    raise _Blocked('Preflight is older than two minutes. Run '
                                   'preflight again, or press Start print '
                                   '(bed clear).',reason='preflight_expired')
            phase='claim'
            try:
                await dispatch_claim()
            except FileExistsError:
                # Claimed between bundle() and claim(): never re-send.
                raise consumed_blocked() from None
            except Exception:
                if consumed:
                    raise  # defensive: claim success proved ownership
                if not 0<=time.time()-req['created']<600:
                    raise _Blocked(expired_message(),reason='staged_expired') from None
                raise  # genuinely not consumed: blocked, retry allowed
            show('sending',sending_message(req['plate_id']),'sending',
                 req=req,grams=grams)
            phase='transmit'
            async with asyncio.timeout(120):
                sent=await transmit(printer,req,data,grams,
                                    AnycubicStartPrintRequestCloud,
                                    cleared=zombie['marker'])
            phase='receipt'
            # Synchronous receipts (see module docstring): cancellation
            # cannot be delivered mid-write, so 'sent' and the final
            # receipt can never land after a handler's 'uncertain', and
            # final=True follows the final write with no await between.
            receipt(base,req,'sent',**sent)
            show('verifying',verifying_message(req['plate_id']),'verifying',
                 req=req,grams=grams)
            phase='verify'
            async with asyncio.timeout(100):
                seen=await verify(printer,req,sent['msgid'],
                                  cleared=zombie['marker'])
            status_name=seen.pop('status')
            phase='receipt'
            receipt(base,req,status_name,**sent,**seen)
            final=True
            # Sensor first: a notification hiccup must not strand it at
            # 'verifying' after a final receipt was written.
            if status_name=='uncertain':
                show('uncertain',uncertain_message(req['plate_id']),'uncertain',
                     req=req,grams=grams)
                pn.async_dismiss(hass,'forgemind_'+req['plate_id'])
                pn.async_create(hass,f"Order sent (msgid {sent['msgid']}) but the printer did not confirm job ForgeMind_{req['plate_id']}. Check the printer and Anycubic Cloud. Do not retry automatically.",title='ForgeMind · Uncertain')
                raise HomeAssistantError('Order sent but not confirmed on the printer. Check the printer and Anycubic Cloud. Do not retry automatically.')
            show(status_name,DONE[status_name].format(pid=req['plate_id'],msgid=sent['msgid']),
                 status_name,req=req,grams=grams)
            pn.async_dismiss(hass,'forgemind_'+req['plate_id'])
            pn.async_create(hass,DONE[status_name].format(pid=req['plate_id'],msgid=sent['msgid']),title='ForgeMind')
        except _Blocked as blocked:
            show(blocked.state,blocked.message,blocked.reason,req=req,
                 grams=grams_arg(),clear=blocked.clear)
            raise HomeAssistantError(blocked.message) from None
        except HomeAssistantError:
            # Post-claim HAError (transmit/verify/cloud) is an uncertain
            # outcome like any other post-claim failure. Pre-claim errors
            # and the intentional final-uncertain error (final=True,
            # receipt + sensor already written) pass through unchanged.
            if req and (consumed or claim_attempted or claim_foreign) \
                    and not final:
                raise HomeAssistantError(
                    consumed_outcome('HomeAssistantError')) from None
            raise
        except asyncio.CancelledError:
            # Settle an in-flight claim first: its executor thread cannot
            # be cancelled and may still create the marker + 'submitting'
            # receipt. Waiting (shielded; claim is a brief local FS job)
            # serializes that before any handler receipt, so nothing can
            # overwrite the outcome written below.
            if claim_task is not None:
                while not claim_task.done():
                    try:await asyncio.shield(claim_task)
                    except asyncio.CancelledError:
                        if claim_task.done():break
                        continue  # repeated cancel: keep settling claim
                    except Exception:break
                if claim_attempted and not consumed and not claim_foreign:
                    # Cancellation beat dispatch_claim's own classification
                    # (or the claim itself): inspect the settled result.
                    # FileExistsError / foreign marker must NOT be treated
                    # as our claim -- that was the re-review blocker: it
                    # overwrote another submission's submitting/sent
                    # receipt with uncertain/declined.
                    if claim_task.cancelled():
                        exc=asyncio.CancelledError()
                    else:
                        exc=claim_task.exception()
                    reconcile_claim(exc)
            if req and not final and consumed:
                # Cancelled during claim/send/verify with the plate
                # consumed by THIS press: uncertain (declined for
                # decline), do-not-retry.
                consumed_outcome('cancelled','cancelled')
            elif req and not final and claim_foreign:
                # Foreign/ambiguous marker: report its
                # already-submitted/in-progress outcome, write NO
                # receipt, send nothing (start and decline alike).
                blocked=consumed_blocked()
                show(blocked.state,blocked.message,blocked.reason,
                     req=req,grams=grams)
            elif not final:
                # Includes claim attempted but marker definitively absent
                # after settling: genuinely not consumed, nothing sent.
                show('blocked','Cancelled. Nothing was sent by this press; '
                     'check the status before pressing again.','cancelled',req=req,
                     grams=grams_arg())
            raise
        except Exception as e:
            if req and (consumed or claim_attempted or claim_foreign):
                if not final:
                    raise HomeAssistantError(
                        consumed_outcome(type(e).__name__)) from None
                # Final receipt + sensor already written; preserve both.
                raise HomeAssistantError('Request consumed. Check the printer and Anycubic Cloud. Do not retry automatically.') from None
            message=(f'Blocked during {phase}: no new order submitted by this '
                     'action. Check the ForgeMind Status sensor, the '
                     'printer and ACE.')
            show('blocked',message,f'{phase}_failed',req=req,
                 grams=grams_arg())
            raise HomeAssistantError(message) from None
    async def perform(service,confirmation,slot,user_id,parent_id,bed_clear=None,start=None):
        await require_admin(user_id,parent_id)
        if lock.locked():raise busy_error()
        async with lock:
            if service in ('preflight','confirm_print'):
                show('preflight',preflight_message(),'preflight')
            try:
                await execute(service,confirmation,slot,bed_clear,start)
            finally:
                # Sync the gate snapshot with what the action just did
                # (blocked-busy, final-printing, ...) without waiting
                # for a listener/tick. Synchronous, cancellation-safe.
                refresh_gate()
    async def start_print(context):
        # The single-button path. The press is the bed-clear/START
        # attestation; the original call context is validated as-is
        # (direct active non-system admin, no parent).
        await require_admin(context.user_id,context.parent_id)
        if lock.locked():raise busy_error()
        async with lock:
            # Flip the sensor before any cloud/filesystem await so the
            # press has obvious, immediate feedback.
            show('preflight',preflight_message(),'preflight')
            try:
                await execute('start',None,None,True,'START')
            finally:
                refresh_gate()
    async def act(call):
        ctx=call.context
        await perform(call.service,call.data['confirmation'],call.data['slot'],
                      ctx.user_id,ctx.parent_id,
                      call.data.get('bed_clear'),call.data.get('start'))
    def by_id(request_id):
        path=base/'forgemind_requests'/(request_id+'.json')
        r=json.loads(path.read_bytes())
        require(r['request_id']==request_id)
        return r['request_id'][:12]+'-'+r['toolpath_sha256'][:12],r['slot']
    async def run_latest(service,context):
        # Kept for compatibility; the dashboard button now calls
        # start_print instead. Preflight acts on the newest staged
        # request; confirm acts only on the exact request that passed
        # preflight within the last two minutes.
        if service=='confirm_print':
            fresh=[rid for rid,(_,checked) in passed.items()
                   if time.monotonic()-checked<=120]
            if len(fresh)!=1:
                raise HomeAssistantError('No preflight passed in the last two minutes. Tap Preflight first, check the bed, then Confirm.')
            try:
                code,slot=await hass.async_add_executor_job(by_id,fresh[0])
            except Exception:
                raise HomeAssistantError('Preflighted request is no longer readable. Ask your agent to re-stage.') from None
            await perform(service,code,slot,context.user_id,context.parent_id,True,'START')
        else:
            try:
                code,slot=await hass.async_add_executor_job(latest)
            except Exception:
                raise HomeAssistantError('No staged print request inside its ten-minute window. Ask your agent to re-stage.') from None
            await perform(service,code,slot,context.user_id,context.parent_id)
    async def clear_zombie_check(job_name,confirm):
        """Press-time re-check for clear_zombie_job; under the lock.
        Returns the user-facing outcome; raises HomeAssistantError with a
        distinct message (and writes NO marker) on any refusal. Never
        sends a cloud order: only update_info_from_api (a read)."""
        if confirm!='CLEAR':
            raise HomeAssistantError('Type CLEAR in the confirm field to '
                                     'clear a stale job. Nothing was changed.')
        if not isinstance(job_name,str) or not job_name.strip():
            raise HomeAssistantError('job_name is required: the exact name of '
                                     'the stale job. Nothing was changed.')
        try:
            printer=target()
        except Exception:
            raise HomeAssistantError('Kobra 3 V2 printer not found in Anycubic '
                                     'Cloud. Nothing was changed.') from None
        try:
            async with asyncio.timeout(45):
                await printer.update_info_from_api(with_project=True)
        except TimeoutError:
            raise HomeAssistantError('Printer check timed out. Nothing was '
                                     'changed; try again.') from None
        except asyncio.CancelledError:
            raise
        except Exception:
            raise HomeAssistantError('Could not refresh the printer from '
                                     'Anycubic Cloud. Nothing was changed.') from None
        try:online=printer.printer_online is True
        except Exception:online=False
        if not online:
            raise HomeAssistantError('Printer appears offline; a stale job '
                                     'cannot be confirmed. Nothing was changed.')
        now=time.time()
        z=assess(printer,zombie['marker'],now)
        if z['kind'] in ('stale','cleared') and z['name']!=job_name:
            raise HomeAssistantError(
                f"job_name {job_name!r} does not match the current stale job "
                f"{z['name']!r}. Nothing was changed.")
        if z['kind']=='cleared':
            return ('already',z)
        if z['kind']=='none':
            raise HomeAssistantError('The printer shows no in-progress job; '
                                     'there is nothing to clear. Nothing was '
                                     'changed.')
        if z['kind']=='resurrected':
            raise HomeAssistantError(z['message'])
        if z['kind']!='stale':
            signs=', '.join(z['signs']) or 'state unknown'
            raise HomeAssistantError(
                f"Job {z['name']!r} is not a stale job ({signs}). Only a job "
                'downloading/checking at 0% for 10+ min with heaters off on '
                'an available printer can be cleared. Nothing was changed.')
        try:
            marker=make_marker(z,now)
            await hass.async_add_executor_job(write_cleared,base,marker)
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception('ForgeMind: zombie marker write failed')
            raise HomeAssistantError('Could not record the cleared stale job. '
                                     'Start stays blocked.') from None
        zombie['marker']=marker;zombie['version']+=1
        return ('cleared',z)
    async def clear_zombie_job(call):
        # Admin-only, same rule + lock as the print services. Never
        # auto-invoked; never cancels/deletes/starts anything in the cloud.
        ctx=call.context
        await require_admin(ctx.user_id,ctx.parent_id)
        if lock.locked():raise busy_error()
        async with lock:
            try:
                outcome,z=await clear_zombie_check(call.data.get('job_name'),
                                                   call.data.get('confirm'))
            finally:
                # Gate snapshot shows the stale/cleared/alarm reason; no
                # status.set, so a final/blocked verdict is never clobbered.
                refresh_gate()
        if outcome=='already':
            pn.async_create(hass,f"Stale job {z['name']} was already cleared; "
                            'nothing changed. '+z['message'],
                            title='ForgeMind · Stale job')
            return
        pn.async_create(hass,
            f"Cleared stale job {z['name']} (id {z['id']}, {z['status']} 0% for "
            f"{z['age']//60} min, heaters off). Nothing was cancelled or sent "
            'in Anycubic Cloud: the Start gate now ignores this exact job '
            'only while it stays downloading/checking at 0% with heaters '
            'off. If it heats, moves or prints, the dashboard shows a Zombie '
            'alarm and Start is blocked. Watch the printer during the next '
            'print; delete the old task/file in the Anycubic app if offered.',
            title='ForgeMind · Stale job cleared')
    hass.data[DOMAIN]={'run_latest':run_latest,'start_print':start_print,
                       'status':status,'refresh_gate':refresh_gate,
                       'clear_zombie_job':clear_zombie_job}
    for name in ('preflight','decline','confirm_print'):
        fields=dict(COMMON)
        if name=='confirm_print':
            fields.update({vol.Required('bed_clear'):vol.In([True]),vol.Required('start'):'START'})
        hass.services.async_register(DOMAIN,name,act,schema=vol.Schema(fields))
    hass.services.async_register(DOMAIN,'clear_zombie_job',clear_zombie_job,
        schema=vol.Schema({vol.Required('job_name'):str,
                           vol.Required('confirm'):'CLEAR'}))
    # First gate snapshot + live listeners before the entities load, so
    # the button's first write already has the right availability.
    ensure_gate_listeners();refresh_gate()
    await discovery.async_load_platform(hass,'button',DOMAIN,{},config)
    await discovery.async_load_platform(hass,'sensor',DOMAIN,{},config)
    return True
