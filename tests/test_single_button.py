"""End-to-end tests for the single-button Start path with a fake HA.

Stubs voluptuous + homeassistant + anycubic_cloud_api, loads the component directory
as a package, and drives async_setup / start_print / old services / tick /
button / sensor against a real staged bundle on disk and a fake printer.
The one-send, already-submitted, lock-busy and cancelled semantics are the
incident regressions under test. No HA installation needed.
"""
import asyncio,hashlib,importlib,importlib.util,json,sys,threading,time,types
from functools import partial
from pathlib import Path
from types import SimpleNamespace
import pytest

HERE=Path(__file__).resolve().parent.parent/'custom_components'/'forgemind'
PID='ab'*16;RID='cd'*16;PID2='12'*16;RID2='ef'*16

# ---- stubs (installed before importing the package) ----
def mod(name,**attrs):
    m=types.ModuleType(name)
    for k,v in attrs.items():setattr(m,k,v)
    sys.modules[name]=m
    return m

class Required:
    def __init__(self,key):self.key=key
    def __hash__(self):return hash(self.key)
    def __eq__(self,other):return isinstance(other,Required) and other.key==self.key
mod('voluptuous',Match=lambda p:p,Required=Required,All=lambda *a:a,
    In=lambda a:a,Coerce=lambda f:f,Schema=lambda fields:fields)

class HomeAssistantError(Exception):pass
async def _load_platform(hass,platform,domain,info,config):
    hass.platforms.append(platform)
def _track_interval(hass,callback,interval):
    hass.tick=callback
def _track_state_change(hass,entity_ids,callback):
    hass.tracked_entities=list(entity_ids);hass.state_change_callback=callback
    return lambda:None
mod('homeassistant')
mod('homeassistant.exceptions',HomeAssistantError=HomeAssistantError)
mod('homeassistant.core',callback=lambda f:f)
mod('homeassistant.helpers')
mod('homeassistant.helpers.discovery',async_load_platform=_load_platform)
mod('homeassistant.helpers.event',async_track_time_interval=_track_interval,
    async_track_state_change_event=_track_state_change)
mod('homeassistant.helpers.device_registry',
    async_get=lambda hass:hass,
    async_entries_for_config_entry=lambda registry,entry_id:registry.devices)
mod('homeassistant.helpers.entity_registry',
    async_get=lambda hass:hass.entity_registry)
mod('homeassistant.components')
mod('homeassistant.components.persistent_notification',
    async_create=lambda hass,message,title=None,notification_id=None:
        hass.notifications.append((title,message,notification_id)),
    async_dismiss=lambda hass,notification_id:hass.dismissed.append(notification_id))
class ButtonEntity:
    hass=None;entity_id=None
    def async_write_ha_state(self):self.writes=getattr(self,'writes',0)+1
class SensorEntity:
    hass=None
    def async_write_ha_state(self):self.writes=getattr(self,'writes',0)+1
mod('homeassistant.components.button',ButtonEntity=ButtonEntity)
mod('homeassistant.components.sensor',SensorEntity=SensorEntity)
class StartPrintRequest:
    def __init__(self,**kw):self.kw=kw
mod('anycubic_cloud_api');mod('anycubic_cloud_api.api')
mod('anycubic_cloud_api.api.functions',AnycubicStartPrintRequestCloud=StartPrintRequest)

spec=importlib.util.spec_from_file_location(
    'forgemind_pkg',HERE/'__init__.py',submodule_search_locations=[str(HERE)])
pkg=importlib.util.module_from_spec(spec);sys.modules['forgemind_pkg']=pkg
spec.loader.exec_module(pkg)
button_mod=importlib.import_module('forgemind_pkg.button')
sensor_mod=importlib.import_module('forgemind_pkg.sensor')
engine=pkg.engine if hasattr(pkg,'engine') else importlib.import_module('forgemind_pkg.engine')

# ---- fakes ----
class Spool:
    def __init__(self):self.spool_present=True;self.edit_status=0;self.material_type='PLA'
class Box:
    def __init__(self):self.box_id=0;self.slots=[Spool() for _ in range(4)]
class Mapping:
    def __init__(self,i):self.spool_index=i;self.paint_index=0
    def as_box_mapping_data(self):return {'s':self.spool_index}
class Project:
    def __init__(self,name):self.name=name
class Api:
    def __init__(self,printer):
        self.printer=printer;self._lan_client=None;self.uploads=0;self.sends=0
        self.send_hang=False
    async def upload_file_to_cloud(self,file_name,file_bytes,temp_file):
        self.uploads+=1;return 42
    async def _send_order_start_print(self,printer,print_request,ams_box_mapping):
        self.sends+=1
        if self.send_hang:await asyncio.sleep(3600)
        printer.latest_project=Project('ForgeMind_'+printer.plate_id)
        printer.latest_project_print_in_progress=True;printer.is_busy=True
        return 'msg-1'
class Printer:
    def __init__(self):
        self._api_parent=Api(self);self.id='p1';self.plate_id=PID
        self.printer_online=True;self.is_available=True;self.is_busy=False
        self.latest_project_print_in_progress=False
        self.latest_project_print_is_paused=False
        self.latest_project=Project('Older_print')
        self.connected_ace_units=1;self.primary_multi_color_box=Box()
        self.block=None;self.entered=None
    async def update_info_from_api(self,with_project=False):
        if self.block is not None and not self.block.is_set():
            self.entered.set();await self.block.wait()
    def build_mapping_for_material_list(self,slot_index_list,material_list):
        return [Mapping(slot_index_list[0])]

ADMIN=SimpleNamespace(is_admin=True,system_generated=False,is_active=True)
USERS={'admin':ADMIN,
       'plain':SimpleNamespace(is_admin=False,system_generated=False,is_active=True),
       'system':SimpleNamespace(is_admin=True,system_generated=True,is_active=True),
       'inactive':SimpleNamespace(is_admin=True,system_generated=False,is_active=False)}
def ctx(user='admin',parent=None):
    return SimpleNamespace(user_id=user,parent_id=parent)

class FakeCoordinator:
    def __init__(self,printer):
        self.printer=printer;self.listeners=[]
    def get_printer_for_device_id(self,dev_id):return self.printer
    def async_add_listener(self,callback):
        self.listeners.append(callback)
        return lambda:None

def _reg_entry(entity_id,key,platform='anycubic_cloud',disabled_by=None):
    return SimpleNamespace(entity_id=entity_id,platform=platform,
        domain=entity_id.split('.')[0],unique_id='AA:BB:CC:DD:EE:FF-'+key,
        disabled_by=disabled_by)

class FakeHass:
    def __init__(self,base,printer):
        self.data={};self.platforms=[];self.notifications=[];self.dismissed=[]
        self.tick=None;self.handlers={}
        self.tracked_entities=None;self.state_change_callback=None
        self.config=SimpleNamespace(path=lambda _:str(base))
        async def get_user(uid):return USERS.get(uid)
        self.auth=SimpleNamespace(async_get_user=get_user)
        self.coordinator=FakeCoordinator(printer)
        entry=SimpleNamespace(entry_id='e1',runtime_data=self.coordinator)
        self.config_entries=SimpleNamespace(async_entries=lambda domain:[entry])
        self.devices=[SimpleNamespace(id='dev1',model='Anycubic Kobra 3 V2')]
        prefix='binary_sensor.garage_anycubic_kobra_3_v2_'
        entries=[_reg_entry(prefix+key,key) for key in
                 ('is_busy','job_in_progress','job_is_paused',
                  'printer_online','is_available')]
        entries.append(_reg_entry(prefix+'mqtt_connection_active',
                                  'mqtt_connection_active'))
        entries.append(_reg_entry('sensor.garage_anycubic_kobra_3_v2_job_progress',
                                  'job_progress'))
        entries.append(_reg_entry(prefix+'is_busy_disabled','is_busy',
                                  disabled_by='integration'))
        self.entity_registry=SimpleNamespace(
            entities={e.entity_id:e for e in entries})
        def register(domain,name,handler,schema=None):
            self.handlers[name]=handler
        self.services=SimpleNamespace(async_register=register)
    async def async_add_executor_job(self,func,*args):
        loop=asyncio.get_running_loop()
        return await loop.run_in_executor(None,partial(func,*args))

async def fast_verify(printer,req,msgid,cleared=None):
    return await engine.verify(printer,req,msgid,window=1.0,interval=0.01,
                               poll_timeout=0.5,cleared=cleared)

async def make(tmp_path,monkeypatch,version='2.9.12'):
    base=tmp_path
    for d in ('forgemind_requests','forgemind_receipts','forgemind_plates',
              'custom_components/anycubic_cloud'):
        (base/d).mkdir(parents=True,exist_ok=True)
    (base/'custom_components/anycubic_cloud/manifest.json').write_text(
        json.dumps({'version':version}))
    printer=Printer();hass=FakeHass(base,printer)
    monkeypatch.setattr(pkg,'verify',fast_verify)
    assert await pkg.async_setup(hass,{}) is True
    assert hass.platforms==['button','sensor']
    status=hass.data[pkg.DOMAIN]['status']
    transitions=[];status.register(lambda:transitions.append(status.state))
    return base,hass,printer,status,transitions

def stage(base,printer,rid=RID,pid=PID,slot=2,grams='3.5',created=None):
    gcode=(b'; printer_settings_id = Anycubic Kobra 3 V2 0.4 nozzle\n'
           b'; filament_type = PLA\nG1 X1 Y1\n')
    sha=hashlib.sha256(gcode).hexdigest();preview='b'*64
    folder=base/'forgemind_plates'/pid;folder.mkdir(parents=True,exist_ok=True)
    (folder/'review.gcode').write_bytes(gcode)
    (folder/'ready.json').write_text(json.dumps(dict(
        dispatch_version=1,preview_sha256=preview,toolpath_sha256=sha,
        printer='Kobra 3 V2 0.4 mm',material='Anycubic PLA',
        settings_and_estimates={'print_sequence':'by layer',
                                'filament used [g]':grams})))
    req=dict(request_id=rid,plate_id=pid,slot=slot,
             created=time.time() if created is None else created,
             toolpath_sha256=sha,preview_sha256=preview)
    (base/'forgemind_requests'/(rid+'.json')).write_text(json.dumps(req))
    printer.plate_id=pid
    return rid[:12]+'-'+sha[:12],req

def start(hass,context=None):
    return hass.data[pkg.DOMAIN]['start_print'](context or ctx())
def receipt(base,rid=RID):
    return json.loads((base/'forgemind_receipts'/(rid+'.json')).read_text())

# ---- the incident: one press, live feedback, second press refused ----
def test_single_press_sends_once_with_live_transitions(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,transitions=await make(tmp_path,monkeypatch)
        stage(base,printer)
        await start(hass)
        assert printer._api_parent.sends==1 and printer._api_parent.uploads==1
        order=[s for s in transitions]
        assert order.index('preflight')<order.index('sending') \
            <order.index('verifying')<order.index('accepted_verified')
        assert status.state=='accepted_verified' and status.plate_id==PID
        assert status.slot==2 and status.grams==3.5
        assert receipt(base)['status']=='accepted_verified'
        # Second press inside the ten-minute window: already_submitted,
        # never a re-send, distinct message with job + time.
        with pytest.raises(HomeAssistantError) as err:
            await start(hass)
        assert f'Already submitted — job ForgeMind_{PID} was sent at ' in str(err.value)
        assert 'Do not press again.' in str(err.value)
        assert status.state=='already_submitted'
        assert printer._api_parent.sends==1
    asyncio.run(run())

def test_press_during_send_reports_in_progress_phase(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        stage(base,printer)
        printer.block=asyncio.Event();printer.entered=asyncio.Event()
        task=asyncio.create_task(start(hass))
        await asyncio.wait_for(printer.entered.wait(),5)
        assert status.state=='preflight'  # flipped before the cloud check
        with pytest.raises(HomeAssistantError) as err:
            await start(hass)
        assert 'Already in progress: preflight…' in str(err.value)
        printer.block.set()
        await asyncio.wait_for(task,10)
        assert printer._api_parent.sends==1
        assert status.state=='accepted_verified'
    asyncio.run(run())

def test_no_staged_distinct_and_clears_sensor(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        with pytest.raises(HomeAssistantError) as err:
            await start(hass)
        assert 'No staged print inside its ten-minute window' in str(err.value)
        assert status.state=='blocked' and status.reason=='no_staged'
        assert status.plate_id is None and printer._api_parent.sends==0
    asyncio.run(run())

def test_admin_gate_unchanged_and_does_not_clobber_status(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        stage(base,printer)
        for context in (ctx('plain'),ctx('system'),ctx('inactive'),
                        ctx('admin',parent='parent-1'),ctx(None)):
            with pytest.raises(HomeAssistantError) as err:
                await start(hass,context)
            assert str(err.value)=='Direct administrator confirmation required'
            assert status.state=='idle'
        assert printer._api_parent.sends==0
        assert not (base/'forgemind_consumed'/PID).exists()
    asyncio.run(run())

def test_printer_busy_blocks_before_claim_and_retry_works(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        stage(base,printer);printer.is_busy=True
        with pytest.raises(HomeAssistantError) as err:
            await start(hass)
        assert 'Printer appears busy' in str(err.value)
        assert status.state=='blocked' and status.reason=='printer_busy'
        assert printer._api_parent.sends==0
        assert not (base/'forgemind_consumed'/PID).exists()
        printer.is_busy=False
        await start(hass)  # not consumed: retry after fixing is allowed
        assert printer._api_parent.sends==1
        assert status.state=='accepted_verified'
    asyncio.run(run())

def test_ace_slot_empty_distinct(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        stage(base,printer)
        printer.primary_multi_color_box.slots[1].spool_present=False
        with pytest.raises(HomeAssistantError) as err:
            await start(hass)
        assert 'ACE slot 2 appears empty' in str(err.value)
        assert status.reason=='ace_slot_empty'
        assert printer._api_parent.sends==0
    asyncio.run(run())

def test_version_pin_blocks_before_claim(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch,version='9.9.9')
        stage(base,printer)
        with pytest.raises(HomeAssistantError) as err:
            await start(hass)
        assert 'version 9.9.9, not the verified 2.9.12' in str(err.value)
        assert status.state=='blocked' and status.reason=='version_pin'
        assert printer._api_parent.sends==0
        assert not (base/'forgemind_consumed'/PID).exists()
    asyncio.run(run())

def test_uncertain_final_and_repress_never_resends(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        async def uncertain(printer_,req,msgid,**_):
            return dict(status='uncertain',polls=1,errors=0,
                        state_only=False,project=None)
        monkeypatch.setattr(pkg,'verify',uncertain)
        stage(base,printer)
        with pytest.raises(HomeAssistantError) as err:
            await start(hass)
        # Intentional final-uncertain error preserved verbatim, receipt
        # not rewritten by the post-claim HAError handler.
        assert str(err.value)==('Order sent but not confirmed on the '
            'printer. Check the printer and Anycubic Cloud. '
            'Do not retry automatically.')
        assert status.state=='uncertain' and receipt(base)['status']=='uncertain'
        assert receipt(base)['msgid']=='msg-1'
        with pytest.raises(HomeAssistantError) as err:
            await start(hass)
        assert 'Do not press again.' in str(err.value)
        assert status.state=='uncertain' and printer._api_parent.sends==1
    asyncio.run(run())

def test_cancelled_mid_send_leaves_uncertain_receipt(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        stage(base,printer);printer._api_parent.send_hang=True
        task=asyncio.create_task(start(hass))
        for _ in range(200):
            if printer._api_parent.sends==1:break
            await asyncio.sleep(0.01)
        assert printer._api_parent.sends==1 and status.state=='sending'
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert receipt(base)['status']=='uncertain'
        assert receipt(base)['reason']=='cancelled'
        assert status.state=='uncertain'
        printer._api_parent.send_hang=False
        with pytest.raises(HomeAssistantError):
            await start(hass)
        assert printer._api_parent.sends==1
    asyncio.run(run())

# ---- Codex fix round: claim cancellation / post-claim errors / receipts ----
def blocking_claim(monkeypatch,after=None):
    """Replace pkg.claim with one that blocks in its executor thread until
    released, then runs the real claim (or `after` instead). Returns
    (entered,release) threading events."""
    entered=threading.Event();release=threading.Event()
    real_claim=engine.claim
    def fake_claim(base,req):
        entered.set()
        assert release.wait(10)
        if after is not None:return after(base,req)
        return real_claim(base,req)
    monkeypatch.setattr(pkg,'claim',fake_claim)
    return entered,release

async def wait_entered(entered):
    for _ in range(500):
        if entered.is_set():return
        await asyncio.sleep(0.01)
    raise AssertionError('claim never entered')

def plant_marker(marker_content,receipt_rid=None,
                 receipt_status='submitting',raise_exc=None):
    """blocking_claim `after` simulating a competing submission claiming
    the plate between bundle() and claim(): it plants the consumed
    marker (content = the other request_id) plus that submission's
    receipt, then either runs the real claim (FileExistsError) or raises
    raise_exc (claim failed for another reason). Returns (after,planted)
    where planted['receipt_bytes'] is the exact receipt bytes that must
    survive untouched."""
    planted={}
    def after(base,req):
        (base/'forgemind_consumed').mkdir(exist_ok=True)
        (base/'forgemind_consumed'/PID).write_text(marker_content)
        if receipt_rid is not None:
            body=dict(status=receipt_status,at=time.time(),
                      request_id=receipt_rid,plate_id=PID,msgid='other-msg')
            planted['receipt_bytes']=json.dumps(body).encode()
            (base/'forgemind_receipts'/(receipt_rid+'.json')).write_bytes(
                planted['receipt_bytes'])
        if raise_exc is not None:raise raise_exc
        return engine.claim(base,req)
    return after,planted

def test_cancelled_during_claim_settles_marker_then_uncertain(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        stage(base,printer)
        entered,release=blocking_claim(monkeypatch)
        task=asyncio.create_task(start(hass))
        await wait_entered(entered)
        task.cancel()
        await asyncio.sleep(0.05)
        # Handler is settling the claim thread: it must not have already
        # reported 'nothing sent' while the marker may still appear.
        assert not task.done() and status.state=='preflight'
        release.set()  # claim thread now creates marker + submitting
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (base/'forgemind_consumed'/PID).exists()
        # Uncertain receipt wins over claim's 'submitting': no regression.
        assert receipt(base)['status']=='uncertain'
        assert receipt(base)['reason']=='cancelled'
        assert status.state=='uncertain' and status.reason=='cancelled'
        assert printer._api_parent.sends==0
        with pytest.raises(HomeAssistantError) as err:
            await start(hass)
        assert 'Do not press again.' in str(err.value)
        assert printer._api_parent.sends==0
    asyncio.run(run())

def test_cancelled_during_claim_failing_before_marker_not_consumed(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        stage(base,printer)
        def fail(base_,req):raise ValueError('validate_time expired')
        entered,release=blocking_claim(monkeypatch,after=fail)
        task=asyncio.create_task(start(hass))
        await wait_entered(entered)
        task.cancel();release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        # Claim definitively failed before the marker: accurate
        # not-consumed report, no uncertain receipt, retry allowed.
        assert not (base/'forgemind_consumed'/PID).exists()
        assert status.state=='blocked' and status.reason=='cancelled'
        assert printer._api_parent.sends==0
        monkeypatch.setattr(pkg,'claim',engine.claim)
        await start(hass)
        assert printer._api_parent.sends==1
        assert status.state=='accepted_verified'
    asyncio.run(run())

def test_cancelled_during_decline_claim_declines_never_sends(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        code,_=stage(base,printer)
        entered,release=blocking_claim(monkeypatch)
        call=SimpleNamespace(service='decline',context=ctx(),
                             data=dict(confirmation=code,slot=2))
        task=asyncio.create_task(hass.handlers['decline'](call))
        await wait_entered(entered)
        task.cancel();release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (base/'forgemind_consumed'/PID).exists()
        assert receipt(base)['status']=='declined'
        assert status.state=='declined'
        assert printer._api_parent.sends==0
        with pytest.raises(HomeAssistantError) as err:
            await start(hass)
        assert 'was declined' in str(err.value)
        assert printer._api_parent.sends==0
    asyncio.run(run())

# ---- fix round 2: cancellation during a COMPETING claim ----
def test_cancelled_during_claim_competing_marker_other_request(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        stage(base,printer)
        # Another submission (different request, same plate) claims while
        # our claim is in flight; our claim gets FileExistsError and the
        # press is cancelled before dispatch_claim can classify it.
        after,planted=plant_marker(RID2,receipt_rid=RID2)
        entered,release=blocking_claim(monkeypatch,after=after)
        task=asyncio.create_task(start(hass))
        await wait_entered(entered)
        task.cancel();release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        # The other submission's receipt is byte-identical, no receipt
        # was written for our request, and nothing was sent.
        assert (base/'forgemind_receipts'/(RID2+'.json')).read_bytes() \
            ==planted['receipt_bytes']
        assert not (base/'forgemind_receipts'/(RID+'.json')).exists()
        assert (base/'forgemind_consumed'/PID).read_text()==RID2
        assert status.state=='uncertain' and status.reason=='consumed_unknown'
        assert 'Do not press again.' in status.message
        assert printer._api_parent.sends==0
        # Re-press also refuses without touching the other receipt.
        with pytest.raises(HomeAssistantError):
            await start(hass)
        assert (base/'forgemind_receipts'/(RID2+'.json')).read_bytes() \
            ==planted['receipt_bytes']
        assert printer._api_parent.sends==0
    asyncio.run(run())

def test_cancelled_during_claim_competing_marker_same_request_sent(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        stage(base,printer)
        # Same request claimed by another submission, already at 'sent':
        # marker content matches our request_id, but FileExistsError
        # proves it is not ours. Its receipt must not become 'uncertain'.
        after,planted=plant_marker(RID,receipt_rid=RID,receipt_status='sent')
        entered,release=blocking_claim(monkeypatch,after=after)
        task=asyncio.create_task(start(hass))
        await wait_entered(entered)
        task.cancel();release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (base/'forgemind_receipts'/(RID+'.json')).read_bytes() \
            ==planted['receipt_bytes']
        assert receipt(base)['status']=='sent'
        assert status.state=='uncertain'
        assert status.reason=='consumed_unfinished'
        assert 'Do not press again.' in status.message
        assert printer._api_parent.sends==0
    asyncio.run(run())

def test_cancelled_during_decline_claim_competing_marker(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        code,_=stage(base,printer)
        # Decline must not overwrite a competing submission's receipt
        # with 'declined' when cancelled during its claim either.
        after,planted=plant_marker(RID2,receipt_rid=RID2)
        entered,release=blocking_claim(monkeypatch,after=after)
        call=SimpleNamespace(service='decline',context=ctx(),
                             data=dict(confirmation=code,slot=2))
        task=asyncio.create_task(hass.handlers['decline'](call))
        await wait_entered(entered)
        task.cancel();release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (base/'forgemind_receipts'/(RID2+'.json')).read_bytes() \
            ==planted['receipt_bytes']
        assert not (base/'forgemind_receipts'/(RID+'.json')).exists()
        assert status.state=='uncertain' and status.reason=='consumed_unknown'
        assert printer._api_parent.sends==0
    asyncio.run(run())

def test_claim_failure_with_foreign_marker_never_overwrites(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        stage(base,printer)
        # Non-cancel path, same hazard: claim fails for another reason
        # (e.g. validate_time) while a foreign marker + submitting
        # receipt exist. Classify the existing submission; write nothing.
        after,planted=plant_marker(
            RID2,receipt_rid=RID2,raise_exc=ValueError('validate_time expired'))
        monkeypatch.setattr(pkg,'claim',lambda b,r:after(b,r))
        with pytest.raises(HomeAssistantError) as err:
            await start(hass)
        assert 'Do not press again.' in str(err.value)
        assert (base/'forgemind_receipts'/(RID2+'.json')).read_bytes() \
            ==planted['receipt_bytes']
        assert not (base/'forgemind_receipts'/(RID+'.json')).exists()
        assert status.state=='uncertain' and status.reason=='consumed_unknown'
        assert printer._api_parent.sends==0
    asyncio.run(run())

def test_claim_failure_same_request_marker_with_submitting_receipt_foreign(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        stage(base,printer)
        # Marker content is our request_id AND a submitting receipt is
        # already recorded, but our claim failed before creating either:
        # a competing same-request submission owns them. Do not overwrite.
        after,planted=plant_marker(
            RID,receipt_rid=RID,raise_exc=ValueError('validate_time expired'))
        monkeypatch.setattr(pkg,'claim',lambda b,r:after(b,r))
        with pytest.raises(HomeAssistantError) as err:
            await start(hass)
        assert 'did not finish cleanly' in str(err.value)
        assert (base/'forgemind_receipts'/(RID+'.json')).read_bytes() \
            ==planted['receipt_bytes']
        assert status.reason=='consumed_unfinished'
        assert printer._api_parent.sends==0
    asyncio.run(run())

def test_claim_failure_unreadable_marker_fails_closed(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        stage(base,printer)
        def after(base_,req):
            (base_/'forgemind_consumed').mkdir(exist_ok=True)
            (base_/'forgemind_consumed'/PID).symlink_to(
                base_/'forgemind_consumed'/'nonexistent-target')
            raise ValueError('validate_time expired')
        monkeypatch.setattr(pkg,'claim',after)
        with pytest.raises(HomeAssistantError):
            await start(hass)
        assert not (base/'forgemind_receipts'/(RID+'.json')).exists()
        assert status.state=='uncertain' and status.reason=='consumed_unknown'
        assert printer._api_parent.sends==0
    asyncio.run(run())

def test_claim_failure_ambiguous_own_marker_consumed_unknown(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        stage(base,printer)
        # Fix round 3: marker content is our request_id and no receipt
        # exists, but our claim FAILED (e.g. its 'submitting' write).
        # That does not prove ownership -- a competing same-request
        # submission paused before its 'submitting' receipt looks
        # identical -- so no uncertain receipt is written; the outcome
        # is consumed_unknown and the marker still blocks any re-send.
        after,_=plant_marker(RID,raise_exc=OSError('submitting write failed'))
        monkeypatch.setattr(pkg,'claim',lambda b,r:after(b,r))
        with pytest.raises(HomeAssistantError) as err:
            await start(hass)
        assert 'already consumed but its outcome is unknown' in str(err.value)
        assert 'Do not press again.' in str(err.value)
        assert not (base/'forgemind_receipts'/(RID+'.json')).exists()
        assert (base/'forgemind_consumed'/PID).read_text()==RID
        assert status.state=='uncertain' and status.reason=='consumed_unknown'
        assert printer._api_parent.sends==0
        # Marker still blocks re-send even with the real claim restored,
        # and still no receipt is fabricated for it.
        monkeypatch.setattr(pkg,'claim',engine.claim)
        with pytest.raises(HomeAssistantError) as err:
            await start(hass)
        assert 'already consumed but its outcome is unknown' in str(err.value)
        assert not (base/'forgemind_receipts'/(RID+'.json')).exists()
        assert printer._api_parent.sends==0
    asyncio.run(run())

def test_decline_claim_failure_ambiguous_marker_no_declined_receipt(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        code,_=stage(base,printer)
        # Same ambiguity on decline: never write 'declined' over a
        # marker this claim did not prove it created.
        after,_=plant_marker(RID,raise_exc=OSError('submitting write failed'))
        monkeypatch.setattr(pkg,'claim',lambda b,r:after(b,r))
        call=SimpleNamespace(service='decline',context=ctx(),
                             data=dict(confirmation=code,slot=2))
        with pytest.raises(HomeAssistantError) as err:
            await hass.handlers['decline'](call)
        assert 'already consumed but its outcome is unknown' in str(err.value)
        assert not (base/'forgemind_receipts'/(RID+'.json')).exists()
        assert status.state=='uncertain' and status.reason=='consumed_unknown'
        assert printer._api_parent.sends==0
    asyncio.run(run())

def test_cancelled_during_claim_ambiguous_marker_no_receipt(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        stage(base,printer)
        # Cancellation path, same ambiguity: settled claim failed with
        # a matching marker and no receipt. Handler must classify
        # consumed_unknown, not write uncertain/declined.
        after,_=plant_marker(RID,raise_exc=OSError('submitting write failed'))
        entered,release=blocking_claim(monkeypatch,after=after)
        task=asyncio.create_task(start(hass))
        await wait_entered(entered)
        task.cancel();release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not (base/'forgemind_receipts'/(RID+'.json')).exists()
        assert (base/'forgemind_consumed'/PID).read_text()==RID
        assert status.state=='uncertain' and status.reason=='consumed_unknown'
        assert printer._api_parent.sends==0
    asyncio.run(run())

def test_claim_genuine_failure_before_marker_blocked_and_retry(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        stage(base,printer)
        def fail(base_,req):raise ValueError('validate_time expired')
        monkeypatch.setattr(pkg,'claim',fail)
        with pytest.raises(HomeAssistantError) as err:
            await start(hass)
        assert 'Blocked during claim' in str(err.value)
        assert status.state=='blocked' and status.reason=='claim_failed'
        assert not (base/'forgemind_consumed'/PID).exists()
        assert printer._api_parent.sends==0
        monkeypatch.setattr(pkg,'claim',engine.claim)
        await start(hass)  # not consumed: retry is allowed
        assert printer._api_parent.sends==1
    asyncio.run(run())

def test_homeassistant_error_after_claim_becomes_uncertain(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        async def boom(printer_,req,msgid,**_):
            raise HomeAssistantError('cloud exploded')
        monkeypatch.setattr(pkg,'verify',boom)
        stage(base,printer)
        with pytest.raises(HomeAssistantError) as err:
            await start(hass)
        assert 'Request consumed.' in str(err.value)
        assert 'Do not retry automatically.' in str(err.value)
        assert status.state=='uncertain'  # not stranded at verifying
        r=receipt(base)
        assert r['status']=='uncertain' and r['reason']=='HomeAssistantError'
        assert r['msgid']=='msg-1' and 'sent_at' in r  # sent metadata kept
        assert printer._api_parent.sends==1
        with pytest.raises(HomeAssistantError):
            await start(hass)
        assert printer._api_parent.sends==1
    asyncio.run(run())

def test_homeassistant_error_before_claim_unchanged(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        stage(base,printer)
        def boom(hass_,message,title=None,notification_id=None):
            raise HomeAssistantError('notification exploded')
        monkeypatch.setattr(pkg.pn,'async_create',boom)
        with pytest.raises(HomeAssistantError) as err:
            await hass.data[pkg.DOMAIN]['run_latest']('preflight',ctx())
        assert str(err.value)=='notification exploded'  # preserved verbatim
        assert status.state=='staged' and status.reason=='preflight_ok'
        # Fix round 4: preflight writes no receipt file at all.
        assert not (base/'forgemind_receipts'/(RID+'.json')).exists()
        assert not (base/'forgemind_consumed'/PID).exists()
        assert printer._api_parent.sends==0
    asyncio.run(run())

def test_failed_uncertain_receipt_write_still_updates_sensor(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        async def boom(printer_,req,msgid,**_):raise RuntimeError('verify died')
        monkeypatch.setattr(pkg,'verify',boom)
        real_receipt=engine.receipt
        def flaky(base_,req,status_,**extra):
            if status_=='uncertain':raise OSError('disk full')
            return real_receipt(base_,req,status_,**extra)
        monkeypatch.setattr(pkg,'receipt',flaky)
        stage(base,printer)
        with pytest.raises(HomeAssistantError) as err:
            await start(hass)
        assert 'Request consumed.' in str(err.value)
        assert status.state=='uncertain'  # sensor updated despite write failure
        # The earlier 'sent' receipt is preserved, msgid intact.
        r=receipt(base)
        assert r['status']=='sent' and r['msgid']=='msg-1'
        assert printer._api_parent.sends==1
    asyncio.run(run())

def test_cancelled_during_verify_uncertain_keeps_sent_metadata(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        async def hang(printer_,req,msgid,**_):await asyncio.sleep(3600)
        monkeypatch.setattr(pkg,'verify',hang)
        stage(base,printer)
        task=asyncio.create_task(start(hass))
        for _ in range(500):
            if status.state=='verifying':break
            await asyncio.sleep(0.01)
        assert status.state=='verifying'
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        r=receipt(base)
        assert r['status']=='uncertain' and r['reason']=='cancelled'
        assert r['msgid']=='msg-1' and r['file_id']==42 and 'sent_at' in r
        assert status.state=='uncertain' and status.reason=='cancelled'
        assert printer._api_parent.sends==1
    asyncio.run(run())

# ---- tick: staged / expiry / final persistence / next staged ----
def test_tick_staged_then_expired_idle(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        _,req=stage(base,printer)
        await hass.tick(None)
        assert status.state=='staged' and status.grams==3.5 and status.slot==2
        assert status.attributes()['seconds_left']>500
        assert any('Start print (bed clear)' in m for _,m,_ in hass.notifications)
        # Window lapses unconsumed: request ages out, sensor goes idle.
        req['created']=time.time()-601
        (base/'forgemind_requests'/(RID+'.json')).write_text(json.dumps(req))
        status.expires_at=time.time()-1
        await hass.tick(None)
        assert status.state=='idle' and status.reason=='staged_expired'
        assert status.message=='Staged print expired — ask your agent to re-stage'
    asyncio.run(run())

def test_tick_final_kept_until_new_staged(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        stage(base,printer)
        await start(hass)
        await hass.tick(None)
        assert status.state=='accepted_verified'  # not clobbered by tick
        printer.is_busy=False;printer.latest_project_print_in_progress=False
        stage(base,printer,rid=RID2,pid=PID2)
        await hass.tick(None)
        assert status.state=='staged' and status.plate_id==PID2
    asyncio.run(run())

def test_tick_stale_scan_does_not_overwrite_newer_status(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        stage(base,printer)
        await hass.tick(None)
        assert status.state=='staged' and status.plate_id==PID
        # A second print is staged; the next tick's scan will see it, but
        # the scan blocks in its executor thread.
        stage(base,printer,rid=RID2,pid=PID2)
        real_scan=pkg.scan_latest
        stale_info=real_scan(base,0)
        assert stale_info['request']['request_id']==RID2
        entered=threading.Event();release=threading.Event()
        def blocking_scan(base_,started):
            entered.set()
            assert release.wait(10)
            return stale_info
        monkeypatch.setattr(pkg,'scan_latest',blocking_scan)
        tick_task=asyncio.create_task(hass.tick(None))
        await wait_entered(entered)
        # An action completes after the scan started and publishes its
        # final status (generation moves).
        status.set('accepted_verified','done','accepted_verified',slot=2,
                   grams=3.5,plate_id=PID,request_id=RID)
        notifications_before=len(hass.notifications)
        release.set()
        await asyncio.wait_for(tick_task,10)
        # Stale scan discarded: final status kept, no stale notification.
        assert status.state=='accepted_verified' and status.plate_id==PID
        assert len(hass.notifications)==notifications_before
        # Next tick rescans fresh and surfaces the new staged print.
        monkeypatch.setattr(pkg,'scan_latest',real_scan)
        await hass.tick(None)
        assert status.state=='staged' and status.plate_id==PID2
        assert status.grams==3.5
    asyncio.run(run())

# ---- fix rounds 3-4: preflight writes no receipt, guard still refuses ----
# Round 3 added the synchronous marker/receipt guard; round 4 removed
# the 'preflight_ok' receipt write entirely (check+write was not atomic
# cross-process, and no reader depended on it). The guard before
# recording passed stays: consumed/protected receipt -> distinct
# refusal, no passed entry, competing receipt byte-identical.
def plant_receipt(receipt_status,marker=None):
    """Plant (during the cloud check) an optional consumed marker and a
    receipt for our request; returns the exact receipt bytes that must
    survive the preflight untouched."""
    def plant(base):
        if marker is not None:
            (base/'forgemind_consumed').mkdir(exist_ok=True)
            (base/'forgemind_consumed'/PID).write_text(marker)
        if receipt_status is None:return None
        body=dict(status=receipt_status,at=time.time(),sent_at=time.time(),
                  request_id=RID,plate_id=PID,msgid='other-msg')
        raw=json.dumps(body).encode()
        (base/'forgemind_receipts'/(RID+'.json')).write_bytes(raw)
        return raw
    return plant

async def preflight_planting(base,hass,printer,plant):
    """Run old-style preflight, planting competing state while check()
    is blocked in the cloud update, then release it. Returns
    (error,planted_receipt_bytes)."""
    printer.block=asyncio.Event();printer.entered=asyncio.Event()
    task=asyncio.create_task(
        hass.data[pkg.DOMAIN]['run_latest']('preflight',ctx()))
    await asyncio.wait_for(printer.entered.wait(),5)
    planted=plant(base)
    printer.block.set()
    with pytest.raises(HomeAssistantError) as err:
        await asyncio.wait_for(task,10)
    return err.value,planted

def test_preflight_competing_claim_during_check_never_overwrites(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        stage(base,printer)
        # Competing submission claims + sends while preflight awaits
        # check(): preflight must refuse, record no pass, and leave
        # the competing 'sent' receipt byte-identical.
        err,planted=await preflight_planting(
            base,hass,printer,plant_receipt('sent',marker=RID))
        assert 'did not finish cleanly' in str(err)
        assert (base/'forgemind_receipts'/(RID+'.json')).read_bytes()==planted
        assert status.state=='uncertain'
        assert status.reason=='consumed_unfinished'
        assert printer._api_parent.sends==0
    asyncio.run(run())

def test_preflight_marker_without_submitting_receipt_blocked(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        stage(base,printer)
        # Marker exists but receipt is still a legacy 'preflight_ok'
        # (competitor paused before 'submitting'): the marker alone
        # refuses -- preflight records no pass, receipt untouched.
        err,planted=await preflight_planting(
            base,hass,printer,plant_receipt('preflight_ok',marker=RID))
        assert 'already consumed but its outcome is unknown' in str(err)
        assert (base/'forgemind_receipts'/(RID+'.json')).read_bytes()==planted
        assert status.state=='uncertain' and status.reason=='consumed_unknown'
        assert printer._api_parent.sends==0
    asyncio.run(run())

def test_preflight_marker_no_receipt_blocked(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        stage(base,printer)
        err,_=await preflight_planting(
            base,hass,printer,plant_receipt(None,marker=RID))
        assert 'already consumed but its outcome is unknown' in str(err)
        assert not (base/'forgemind_receipts'/(RID+'.json')).exists()
        assert status.state=='uncertain' and status.reason=='consumed_unknown'
        assert printer._api_parent.sends==0
    asyncio.run(run())

@pytest.mark.parametrize('receipt_status,state,reason',[
    ('submitting','uncertain','consumed_unfinished'),
    ('sent','uncertain','consumed_unfinished'),
    ('accepted_verified','already_submitted','already_submitted'),
    ('accepted','already_submitted','already_submitted'),
    ('declined','declined','declined'),
    ('uncertain','uncertain','already_uncertain'),
])
def test_preflight_existing_receipt_blocks_and_records_no_pass(
        tmp_path,monkeypatch,receipt_status,state,reason):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        code,_=stage(base,printer)
        # No marker, but a protected submitting/sent/final/uncertain/
        # declined receipt appears during check(): preflight writes
        # no receipt and must not record a passed preflight that a
        # later confirm could act on (confirm would otherwise claim
        # the absent marker and send).
        err,planted=await preflight_planting(
            base,hass,printer,plant_receipt(receipt_status))
        assert status.state==state and status.reason==reason
        assert (base/'forgemind_receipts'/(RID+'.json')).read_bytes()==planted
        assert printer._api_parent.sends==0
        call=SimpleNamespace(service='confirm_print',context=ctx(),
                             data=dict(confirmation=code,slot=2,
                                       bed_clear=True,start='START'))
        with pytest.raises(HomeAssistantError) as err2:
            await hass.handlers['confirm_print'](call)
        assert 'No successful preflight' in str(err2.value)
        assert status.reason=='preflight_required'
        assert (base/'forgemind_receipts'/(RID+'.json')).read_bytes()==planted
        assert not (base/'forgemind_consumed'/PID).exists()
        assert printer._api_parent.sends==0
    asyncio.run(run())

def test_preflight_unreadable_receipt_fails_closed(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        stage(base,printer)
        def plant(base_):
            raw=b'{not json'
            (base_/'forgemind_receipts'/(RID+'.json')).write_bytes(raw)
            return raw
        err,planted=await preflight_planting(base,hass,printer,plant)
        assert 'already consumed but its outcome is unknown' in str(err)
        assert (base/'forgemind_receipts'/(RID+'.json')).read_bytes()==planted
        assert status.state=='uncertain' and status.reason=='consumed_unknown'
        assert printer._api_parent.sends==0
    asyncio.run(run())

def test_repeat_preflight_ok_and_writes_no_receipt(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        stage(base,printer)
        run_latest=hass.data[pkg.DOMAIN]['run_latest']
        receipt_path=base/'forgemind_receipts'/(RID+'.json')
        await run_latest('preflight',ctx())
        assert status.state=='staged' and status.reason=='preflight_ok'
        # Fix round 4: success is carried by passed dict + sensor only.
        assert not receipt_path.exists()
        await run_latest('preflight',ctx())  # legit repeat still works
        assert status.state=='staged' and status.reason=='preflight_ok'
        assert not receipt_path.exists()
        assert not (base/'forgemind_consumed'/PID).exists()
        assert printer._api_parent.sends==0
        # Confirm after preflight still works; the receipt file first
        # appears via claim/send/final, ending at the final status.
        await run_latest('confirm_print',ctx())
        assert printer._api_parent.sends==1
        assert status.state=='accepted_verified'
        assert receipt(base)['status']=='accepted_verified'
    asyncio.run(run())

def test_preflight_tolerates_legacy_preflight_ok_receipt(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        stage(base,printer)
        # A 'preflight_ok' receipt left by an older version, no marker:
        # not a protected outcome. Preflight succeeds, leaves the file
        # byte-identical (it writes no receipt), confirm still works
        # and claim/send/final supersede it.
        planted=plant_receipt('preflight_ok')(base)
        run_latest=hass.data[pkg.DOMAIN]['run_latest']
        await run_latest('preflight',ctx())
        assert status.state=='staged' and status.reason=='preflight_ok'
        assert (base/'forgemind_receipts'/(RID+'.json')).read_bytes()==planted
        assert printer._api_parent.sends==0
        await run_latest('confirm_print',ctx())
        assert printer._api_parent.sends==1
        assert status.state=='accepted_verified'
        assert receipt(base)['status']=='accepted_verified'
    asyncio.run(run())

# ---- old services keep their semantics ----
def test_old_preflight_then_confirm_still_works(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        stage(base,printer)
        run_latest=hass.data[pkg.DOMAIN]['run_latest']
        await run_latest('preflight',ctx())
        assert status.state=='staged' and status.reason=='preflight_ok'
        assert not (base/'forgemind_receipts'/(RID+'.json')).exists()
        assert printer._api_parent.sends==0
        await run_latest('confirm_print',ctx())
        assert printer._api_parent.sends==1
        assert status.state=='accepted_verified'
        assert receipt(base)['status']=='accepted_verified'
    asyncio.run(run())

def test_old_confirm_without_preflight_refused_distinctly(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        code,_=stage(base,printer)
        call=SimpleNamespace(service='confirm_print',context=ctx(),
                             data=dict(confirmation=code,slot=2,
                                       bed_clear=True,start='START'))
        with pytest.raises(HomeAssistantError) as err:
            await hass.handlers['confirm_print'](call)
        assert 'No successful preflight' in str(err.value)
        assert status.reason=='preflight_required'
        assert printer._api_parent.sends==0
        assert not (base/'forgemind_consumed'/PID).exists()
    asyncio.run(run())

def test_decline_service_then_start_reports_declined(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        code,_=stage(base,printer)
        call=SimpleNamespace(service='decline',context=ctx(),
                             data=dict(confirmation=code,slot=2))
        await hass.handlers['decline'](call)
        assert status.state=='declined' and receipt(base)['status']=='declined'
        with pytest.raises(HomeAssistantError) as err:
            await start(hass)
        assert 'was declined' in str(err.value)
        assert status.state=='declined' and printer._api_parent.sends==0
    asyncio.run(run())

# ---- button + sensor entities ----
def test_single_button_and_sensor_entities(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,_=await make(tmp_path,monkeypatch)
        buttons=[];sensors=[]
        await button_mod.async_setup_platform(hass,{},buttons.extend)
        await sensor_mod.async_setup_platform(hass,{},sensors.extend)
        assert len(buttons)==1 and len(sensors)==1
        button,sensor=buttons[0],sensors[0]
        assert button._attr_name=='ForgeMind Start Print'
        assert button._attr_unique_id=='forgemind_start_print'
        assert sensor._attr_name=='ForgeMind Status'
        assert sensor._attr_unique_id=='forgemind_status'
        sensor.hass=hass
        await sensor.async_added_to_hass()
        stage(base,printer)
        await hass.tick(None)
        assert sensor.native_value=='staged'
        assert sensor.extra_state_attributes['grams']==3.5
        writes_before=sensor.writes
        button._context=ctx()
        await button.async_press()
        assert printer._api_parent.sends==1
        assert sensor.native_value=='accepted_verified'
        assert sensor.writes>writes_before  # live writes during the sequence
        await sensor.async_will_remove_from_hass()
        # No-context press fails closed.
        button._context=None
        with pytest.raises(HomeAssistantError):
            await button.async_press()
        assert printer._api_parent.sends==1
    asyncio.run(run())

def test_manifest_and_no_old_button_entities():
    manifest=json.loads((HERE/'manifest.json').read_text())
    assert manifest==dict(domain='forgemind',name='ForgeMind',
        version='1.5.0',documentation='https://github.com/huaban28/forgemind',
        integration_type='service',
        dependencies=['anycubic_cloud','persistent_notification'],
        codeowners=[],iot_class='cloud_push')
    src=(HERE/'button.py').read_text()
    assert 'forgemind_preflight' not in src
    assert 'forgemind_confirm_print' not in src
    for name in ('__init__.py','button.py','sensor.py','state.py'):
        assert 'homeassistant' not in (HERE/'state.py').read_text()

# ---- Start-button gate (v1.4.0): greyed unless staged + idle ----
async def make_entities(tmp_path,monkeypatch):
    base,hass,printer,status,_=await make(tmp_path,monkeypatch)
    buttons=[];sensors=[]
    await button_mod.async_setup_platform(hass,{},buttons.extend)
    await sensor_mod.async_setup_platform(hass,{},sensors.extend)
    button,sensor=buttons[0],sensors[0]
    button.entity_id='button.forgemind_start_print'
    sensor.hass=hass
    await button.async_added_to_hass()
    await sensor.async_added_to_hass()
    return base,hass,printer,status,button,sensor

def test_gate_listeners_registered_coordinator_and_entities(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,button,sensor=await make_entities(tmp_path,monkeypatch)
        # Coordinator listener + exactly the five printer binary_sensors
        # (not mqtt, not the progress sensor, not the disabled entry).
        assert len(hass.coordinator.listeners)==1
        assert hass.tracked_entities==[
            'binary_sensor.garage_anycubic_kobra_3_v2_is_available',
            'binary_sensor.garage_anycubic_kobra_3_v2_is_busy',
            'binary_sensor.garage_anycubic_kobra_3_v2_job_in_progress',
            'binary_sensor.garage_anycubic_kobra_3_v2_job_is_paused',
            'binary_sensor.garage_anycubic_kobra_3_v2_printer_online']
        # Registration is idempotent across ticks.
        await hass.tick(None);await hass.tick(None)
        assert len(hass.coordinator.listeners)==1
        # Setup already took a gate snapshot: idle printer, no staged
        # print -> button greyed, sensor grey and explaining.
        assert status.printer_idle is True
        assert button.available is False
        assert sensor.extra_state_attributes['color']=='grey'
        assert sensor.extra_state_attributes['start_available'] is False
        assert 'No staged print' in sensor.extra_state_attributes['message']
    asyncio.run(run())

def test_button_available_only_when_staged_and_idle_live_flips(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,button,sensor=await make_entities(tmp_path,monkeypatch)
        stage(base,printer)
        assert button.available is False  # not seen by a tick yet
        await hass.tick(None)
        assert status.state=='staged' and button.available is True
        attrs=sensor.extra_state_attributes
        assert attrs['color']=='green' and attrs['start_available'] is True
        assert button.extra_state_attributes['start_available'] is True
        writes=button.writes
        # Printer starts another job: entity state-change listener flips
        # the gate live -- greyed, amber, message explains, still staged.
        printer.is_busy=True;printer.is_available=False
        printer.latest_project_print_in_progress=True
        hass.state_change_callback(SimpleNamespace())
        assert button.available is False and button.writes>writes
        attrs=sensor.extra_state_attributes
        assert status.state=='staged' and attrs['color']=='amber'
        assert attrs['reason']=='printer_busy'
        assert 'Start is unavailable until it is idle' in attrs['message']
        # Coordinator update with no change: no extra writes.
        writes=button.writes
        hass.coordinator.listeners[0]()
        assert button.writes==writes
        # Print finishes: coordinator listener un-greys it again.
        printer.is_busy=False;printer.is_available=True
        printer.latest_project_print_in_progress=False
        hass.coordinator.listeners[0]()
        assert button.available is True
        assert sensor.extra_state_attributes['color']=='green'
        # Offline also greys it, red, with the offline explanation.
        printer.printer_online=False
        hass.state_change_callback(SimpleNamespace())
        assert button.available is False
        attrs=sensor.extra_state_attributes
        assert attrs['color']=='red' and 'offline' in attrs['message']
        printer.printer_online=True
        hass.state_change_callback(SimpleNamespace())
        assert button.available is True
        assert printer._api_parent.sends==0  # gate flips never send
    asyncio.run(run())

def test_blocked_busy_press_recovers_when_printer_idles(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,button,sensor=await make_entities(tmp_path,monkeypatch)
        stage(base,printer);await hass.tick(None)
        assert button.available is True
        # Busy at press time (gate snapshot stale): safety sequence
        # still refuses distinctly, button greys, sensor red.
        printer.is_busy=True;printer.is_available=False
        with pytest.raises(HomeAssistantError):
            await start(hass)
        assert status.state=='blocked' and button.available is False
        assert sensor.extra_state_attributes['color']=='red'
        assert printer._api_parent.sends==0
        assert not (base/'forgemind_consumed'/PID).exists()
        # Printer idles inside the window: back to staged/available,
        # retry press sends exactly once, final state greys it again.
        printer.is_busy=False;printer.is_available=True
        hass.coordinator.listeners[0]()
        assert status.state=='staged' and button.available is True
        button._context=ctx()
        await button.async_press()
        assert printer._api_parent.sends==1
        assert status.state=='accepted_verified'
        assert button.available is False
        # Our job is now printing: amber, not green, until it finishes.
        assert sensor.extra_state_attributes['color']=='amber'
    asyncio.run(run())

def test_ace_blocked_recovers_only_when_slot_fixed(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,button,sensor=await make_entities(tmp_path,monkeypatch)
        stage(base,printer);await hass.tick(None)
        printer.primary_multi_color_box.slots[1].spool_present=False
        with pytest.raises(HomeAssistantError):
            await start(hass)
        assert status.state=='blocked' and status.reason=='ace_slot_empty'
        assert button.available is False
        # Tick/listener while the slot is still empty: stays blocked.
        await hass.tick(None)
        assert status.state=='blocked' and button.available is False
        # Load PLA: gate refresh re-checks the slot and recovers.
        printer.primary_multi_color_box.slots[1].spool_present=True
        hass.data[pkg.DOMAIN]['refresh_gate']()
        assert status.state=='staged' and button.available is True
        await start(hass)
        assert printer._api_parent.sends==1
    asyncio.run(run())

def test_staged_expires_button_greys_and_sensor_explains(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,button,sensor=await make_entities(tmp_path,monkeypatch)
        stage(base,printer)
        await hass.tick(None)
        assert status.state=='staged' and button.available is True
        # Window lapses: availability is time-checked even before the
        # next tick writes, then the tick expires it to idle/grey.
        # (Age the request file too, so the tick scan sees it expired.)
        req=json.loads((base/'forgemind_requests'/(RID+'.json')).read_text())
        req['created']=time.time()-601
        (base/'forgemind_requests'/(RID+'.json')).write_text(json.dumps(req))
        status.expires_at=time.time()-1
        assert button.available is False
        assert 'expired' in sensor.extra_state_attributes['message']
        await hass.tick(None)
        assert status.state=='idle' and status.reason=='staged_expired'
        assert button.available is False
        assert sensor.extra_state_attributes['color']=='grey'
        assert printer._api_parent.sends==0
    asyncio.run(run())

def test_gate_unavailable_during_sequence_and_no_staged(tmp_path,monkeypatch):
    async def run():
        base,hass,printer,status,button,sensor=await make_entities(tmp_path,monkeypatch)
        assert button.available is False  # no staged
        stage(base,printer);await hass.tick(None)
        assert button.available is True
        printer.block=asyncio.Event();printer.entered=asyncio.Event()
        task=asyncio.create_task(start(hass))
        await asyncio.wait_for(printer.entered.wait(),5)
        assert status.state=='preflight' and button.available is False
        assert sensor.extra_state_attributes['color']=='amber'
        printer.block.set()
        await asyncio.wait_for(task,10)
        assert status.state=='accepted_verified'
        assert button.available is False  # final
        assert printer._api_parent.sends==1
    asyncio.run(run())
