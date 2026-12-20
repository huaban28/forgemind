"""v1.5.0 stale ("zombie") cloud job tests.

Incident regression: A cloud job stuck downloading 0% for 40+ min,
heaters off, printer available/not busy, print_in_progress True. Pure
tests use the top-level zombie/state/engine modules; service tests reuse
the fake-HA harness from test_single_button (stubs + forgemind_pkg).
"""
import asyncio,json,os,sys,time
from pathlib import Path
from types import SimpleNamespace
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parent.parent/'custom_components'/'forgemind'))
import zombie,state,engine
import test_single_button as sb

ZJOB='ForgeMind_deadbeef';ZID=987654321
RID=sb.RID;PID=sb.PID

class ZProject:
    def __init__(self,name,id,created):
        self.name=name;self.id=id;self.created_timestamp=created

def zombify(p,age=2400,now=None,name=ZJOB,id=ZID,created=None,
            status='downloading',progress=0,nozzle=0,bed=0):
    """Make p present the incident's stale job (printer-level attrs as in
    anycubic_cloud 2.9.12; the project carries name/id/created)."""
    now=time.time() if now is None else now
    created=now-age if created is None else created
    p.latest_project=ZProject(name,id,created)
    p.latest_project_name=name
    p.latest_project_created_timestamp=created
    p.latest_project_print_status=status
    p.latest_project_progress_percentage=progress
    p.latest_project_target_nozzle_temp=nozzle
    p.latest_project_target_hotbed_temp=bed
    p.latest_project_print_in_progress=True
    p.latest_project_print_is_paused=False
    p.printer_online=True;p.is_available=True;p.is_busy=False
    return p

def zprinter(**kw):return zombify(sb.Printer(),**kw)
def marker_for(p,now=None):
    z=zombie.assess(p,None,now)
    assert z['kind']=='stale'
    return zombie.make_marker(z,now)
def run(coro):return asyncio.run(coro)

def staged_status(now=None):
    now=time.time() if now is None else now
    s=state.Status(now=now)
    s.set('staged',state.staged_message(3.5,2),'staged',slot=2,grams=3.5,
          plate_id=PID,request_id=RID,staged_at=now-60,expires_at=now+540,
          now=now)
    return s
def gate(p,cleared=None,s=None,now=None):
    s=s or staged_status(now)
    s.apply_printer_gate(*state.printer_idle(p,cleared,now),now=now)
    return s,state.gate_info(s,now=now)

# Mutations that break the stale conditions (blockers for a clear).
BLOCKERS={
    'is_busy':dict(is_busy=True),
    'busy_unavailable':dict(is_busy=True,is_available=False),
    'nozzle_heating':dict(latest_project_target_nozzle_temp=210),
    'bed_heating':dict(latest_project_target_hotbed_temp=60),
    'progress':dict(latest_project_progress_percentage=3),
    'progress_bool':dict(latest_project_progress_percentage=True),
    'progress_none':dict(latest_project_progress_percentage=None),
    'paused':dict(latest_project_print_is_paused=True,
                  latest_project_print_status='paused'),
    'preheating':dict(latest_project_print_status='preheating'),
    'printing':dict(latest_project_print_status='printing'),
    'unavailable':dict(is_available=False),
    'nozzle_unknown':dict(latest_project_target_nozzle_temp=None),
    'bed_unknown':dict(latest_project_target_hotbed_temp=None),
    'heaters_bool':dict(latest_project_target_nozzle_temp=False),
}
def mutate(p,changes):
    for k,v in changes.items():setattr(p,k,v)
    return p

# ---- 1. detection ----
@pytest.mark.parametrize('status',['downloading','checking'])
def test_zombie_detected_stale_blocks_and_never_says_printing(status):
    now=time.time();p=zprinter(status=status,now=now)
    z=zombie.assess(p,None,now)
    assert z['kind']=='stale' and z['signs']==[] and z['age']==2400
    idle,reason,message=state.printer_idle(p,None,now)
    assert (idle,reason)==(False,'stale_downloading')
    assert ZJOB in message and status in message and '40 min' in message
    assert 'NOT clear by itself' in message and 'clear_zombie_job' in message
    assert 'printing' not in message.lower()
    s,g=gate(p,now=now)
    assert g['available'] is False and g['color']=='red'
    assert g['display_label']=='Stale job' and g['reason']=='stale_downloading'
    assert 'clear_zombie_job' in g['message'] and 'Staged print ready' in g['message']
    # idle (nothing staged): message surfaces the stale job, not 'printing'
    s=state.Status(now=now)
    s,g=gate(p,s=s,now=now)
    assert g['display_label']=='Stale job' and g['color']=='red'
    assert ZJOB in g['message'] and 'No staged print' in g['message']
    assert 'Printer is printing' not in g['message']
    assert state.classify_printer(p,2,None,now)[0]=='stale_downloading'
    with pytest.raises(ValueError):run(engine.check(p,2,3.5))

def test_idle_printer_and_old_fakes_still_idle():
    p=sb.Printer()  # no new attrs at all, not in progress
    assert zombie.assess(p)['kind']=='none'
    assert state.printer_idle(p)==(True,None,None)
    assert state.printer_idle(p,{'junk':1})==(True,None,None)
    # In progress without the new attrs: busy, exactly as before.
    p.latest_project_print_in_progress=True
    assert zombie.assess(p)['kind']=='busy'
    assert state.printer_idle(p)[1]=='printer_busy'

# ---- 2. not yet stale ----
def test_not_yet_stale_is_busy():
    now=time.time();p=zprinter(age=300,now=now)
    z=zombie.assess(p,None,now)
    assert z['kind']=='busy' and 'job only 300 s old' in z['signs']
    assert state.printer_idle(p,None,now)[1]=='printer_busy'
    assert zombie.assess(p,None,now-1000)['kind']=='busy'  # future created
    p.latest_project.created_timestamp=None;p.latest_project_created_timestamp=None
    assert zombie.assess(p,None,now)['kind']=='busy'  # age unknown

# ---- 3. blockers: never stale ----
@pytest.mark.parametrize('name',sorted(BLOCKERS))
def test_blockers_not_stale_and_check_refuses(name):
    now=time.time();p=mutate(zprinter(now=now),BLOCKERS[name])
    z=zombie.assess(p,None,now)
    assert z['kind']=='busy' and z['signs']
    idle,reason,_=state.printer_idle(p,None,now)
    assert idle is False and reason!='stale_downloading'
    with pytest.raises(ValueError):run(engine.check(p,2,3.5))

@pytest.mark.parametrize('field,value',[('name',''),('name',None),('id',None),
                                        ('id','123'),('id',True),('created',0)])
def test_identity_missing_not_stale(field,value):
    now=time.time();p=zprinter(now=now)
    if field=='name':p.latest_project.name=value;p.latest_project_name=value
    elif field=='id':p.latest_project.id=value
    else:p.latest_project.created_timestamp=value;p.latest_project_created_timestamp=value
    assert zombie.assess(p,None,now)['kind']=='busy'

def test_offline_reports_offline():
    p=zprinter();p.printer_online=False
    assert state.printer_idle(p)[1]=='printer_offline'
    assert state.classify_printer(p,2)[0]=='printer_offline'

def test_raising_attrs_fail_closed():
    class Broken(sb.Printer):
        @property
        def latest_project_target_nozzle_temp(self):raise RuntimeError('x')
    p=Broken();zombify_attrs=zprinter()
    for k in ('latest_project','latest_project_name','latest_project_created_timestamp',
              'latest_project_print_status','latest_project_progress_percentage',
              'latest_project_target_hotbed_temp'):
        setattr(p,k,getattr(zombify_attrs,k))
    p.latest_project_print_in_progress=True
    assert zombie.assess(p)['kind']=='busy'
    assert state.printer_idle(p)[0] is False

# ---- 5/6/7. cleared, other jobs, resurrection (pure) ----
def test_cleared_is_idle_amber_with_warning_and_check_passes():
    now=time.time();p=zprinter(now=now);m=marker_for(p,now)
    assert zombie.assess(p,m,now)['kind']=='cleared'
    idle,reason,message=state.printer_idle(p,m,now)
    assert (idle,reason)==(True,'zombie_cleared')
    assert 'Warning: cleared stale job '+ZJOB in message and 'watch the printer' in message
    s,g=gate(p,m,now=now)
    assert g['available'] is True and g['color']=='amber'
    assert g['display_label']=='Ready'
    assert g['message'].startswith('Staged print ready') and 'Warning: cleared' in g['message']
    s,g=gate(p,m,s=state.Status(now=now),now=now)
    assert g['color']=='amber' and 'Warning: cleared' in g['message']
    assert g['available'] is False
    assert state.classify_printer(p,2,m,now) is None  # ACE fine
    assert len(run(engine.check(p,2,3.5,cleared=m)))==1
    # still checks ACE under a cleared zombie
    p.primary_multi_color_box.slots[1].spool_present=False
    assert state.classify_printer(p,2,m,now)[0]=='ace_slot_empty'
    with pytest.raises(ValueError):run(engine.check(p,2,3.5,cleared=m))

@pytest.mark.parametrize('other',[
    dict(name='ForgeMind_other'),                       # other stale job
    dict(id=ZID+1),                                  # same name, other id
    dict(created_shift=5),                           # other instance
    dict(name='Someone_else',progress=50,nozzle=210,status='printing'),
    dict(name='ForgeMind_new',age=30),                  # fresh new download
])
def test_marker_for_other_job_never_idles(other):
    now=time.time();m=marker_for(zprinter(now=now),now)
    shift=other.pop('created_shift',0)
    p=zprinter(now=now,**other)
    if shift:
        p.latest_project.created_timestamp+=shift
        p.latest_project_created_timestamp+=shift
    if other.get('status')=='printing':p.is_busy=True;p.is_available=False
    z=zombie.assess(p,m,now)
    assert z['kind'] in ('stale','busy')  # never cleared, never resurrected
    idle,reason,_=state.printer_idle(p,m,now)
    assert idle is False and reason in ('stale_downloading','printer_busy')
    s,g=gate(p,m,now=now)
    assert g['available'] is False
    with pytest.raises(ValueError):run(engine.check(p,2,3.5,cleared=m))

RESURRECT={k:BLOCKERS[k] for k in ('progress','preheating','printing',
           'nozzle_heating','bed_heating','is_busy','busy_unavailable',
           'paused','unavailable','nozzle_unknown')}
@pytest.mark.parametrize('name',sorted(RESURRECT))
def test_resurrection_alarm_blocks_everywhere(name):
    now=time.time();p=zprinter(now=now);m=marker_for(p,now)
    mutate(p,RESURRECT[name])
    z=zombie.assess(p,m,now)
    assert z['kind']=='resurrected' and z['signs']
    idle,reason,message=state.printer_idle(p,m,now)
    assert (idle,reason)==(False,'zombie_resurrected')
    assert message.startswith('ALARM: cleared stale job '+ZJOB)
    assert 'power the printer off' in message
    for s in (staged_status(now),state.Status(now=now)):
        s,g=gate(p,m,s=s,now=now)
        assert g['available'] is False and g['color']=='red'
        assert g['display_label']=='Zombie alarm' and g['reason']=='zombie_resurrected'
        assert g['message'].startswith('ALARM')
    assert state.classify_printer(p,2,m,now)[0]=='zombie_resurrected'
    with pytest.raises(ValueError):run(engine.check(p,2,3.5,cleared=m))

def test_resurrected_blocked_does_not_auto_recover():
    now=time.time();p=zprinter(now=now);m=marker_for(p,now)
    s=staged_status(now)
    s.set('blocked','alarm','zombie_resurrected',now=now)
    p.latest_project_progress_percentage=0  # inert again
    assert s.apply_printer_gate(*state.printer_idle(p,m,now),now=now)!='recovered'
    assert s.state=='blocked' and s.reason=='zombie_resurrected'
    assert state.gate_info(s,now=now)['available'] is False

def test_cloud_drops_job_marker_harmless():
    now=time.time();p=zprinter(now=now);m=marker_for(p,now)
    p.latest_project_print_in_progress=False;p.latest_project_print_status='failed'
    assert zombie.assess(p,m,now)['kind']=='none'
    assert state.printer_idle(p,m,now)==(True,None,None)
    assert len(run(engine.check(p,2,3.5,cleared=m)))==1

# ---- 9. stale blocked recovery (pure) ----
def test_stale_blocked_recovers_after_clear():
    now=time.time();p=zprinter(now=now)
    s=staged_status(now)
    s.set('blocked','stale','stale_downloading',now=now)
    assert s.apply_printer_gate(*state.printer_idle(p,None,now),now=now)=='gate'
    g=state.gate_info(s,now=now)
    assert g['color']=='red' and 'clear_zombie_job' in g['message']
    m=marker_for(p,now)
    assert s.apply_printer_gate(*state.printer_idle(p,m,now),now=now)=='recovered'
    assert s.state=='staged' and state.gate_info(s,now=now)['available'] is True

# ---- engine transmit/verify with the cleared zombie visible ----
class StayZombieApi(sb.Api):
    async def _send_order_start_print(self,printer,print_request,ams_box_mapping):
        self.sends+=1;return 'msg-z'

def test_transmit_both_checks_pass_with_cleared_zombie():
    p=zprinter();m=marker_for(p);p._api_parent=StayZombieApi(p)
    r=dict(request_id=RID,plate_id=PID,slot=2,created=time.time())
    out=run(engine.transmit(p,r,b'G1',3.5,sb.StartPrintRequest,cleared=m))
    assert out['msgid']=='msg-z' and p._api_parent.sends==1
    p2=zprinter();p2._api_parent=StayZombieApi(p2)  # no marker: refused
    with pytest.raises(ValueError):
        run(engine.transmit(p2,r,b'G1',3.5,sb.StartPrintRequest))
    assert p2._api_parent.sends==0 and p2._api_parent.uploads==0

class ScriptPrinter(sb.Printer):
    def __init__(self):super().__init__();self.script=[]
    async def update_info_from_api(self,with_project=False):
        if self.script:
            for k,v in self.script.pop(0).items():setattr(self,k,v)

def vf(p,msgid,m):
    r=dict(request_id=RID,plate_id=PID,slot=2,created=time.time())
    return run(engine.verify(p,r,msgid,window=0.3,interval=0.01,
                             poll_timeout=0.1,cleared=m))

def test_verify_cleared_zombie_visible_accepted_then_verified():
    p=zombify(ScriptPrinter());m=marker_for(p)
    out=vf(p,'msg-z',m)
    assert out['status']=='accepted' and out['polls']>0 and not out['state_only']
    assert vf(p,None,m)['status']=='uncertain'  # existing no-msgid rule
    p.script=[{},dict(latest_project=sb.Project('ForgeMind_'+PID),is_busy=True,
                      latest_project_print_status='preheating')]
    out=vf(p,'msg-z',m)
    assert out['status']=='accepted_verified' and out['project']=='ForgeMind_'+PID
    # Without the marker the zombie is a foreign running job: uncertain.
    p=zombify(ScriptPrinter())
    out=vf(p,'msg-z',None)
    assert out['status']=='uncertain' and out['project']==ZJOB

def test_verify_zombie_resurrects_uncertain():
    p=zombify(ScriptPrinter());m=marker_for(p)
    p.script=[{},dict(latest_project_target_nozzle_temp=210)]
    out=vf(p,'msg-z',m)
    assert out['status']=='uncertain' and out['project']==ZJOB

# ---- 8. persistence ----
def test_marker_round_trip_atomic_and_perms(tmp_path):
    p=zprinter();m=marker_for(p)
    zombie.write_cleared(tmp_path,m)
    path=tmp_path/'forgemind_receipts'/'zombie_cleared.json'
    assert zombie.read_cleared(tmp_path)==m
    assert m['project_name']==ZJOB and m['project_id']==ZID
    assert m['created_timestamp']==p.latest_project.created_timestamp
    assert m['reason']=='stale_downloading' and m['print_status']=='downloading'
    assert oct(path.stat().st_mode&0o777)=='0o644'
    assert [x.name for x in path.parent.iterdir()]==['zombie_cleared.json']
    with pytest.raises(ValueError):zombie.write_cleared(tmp_path,dict(m,project_id='1'))
    assert zombie.read_cleared(tmp_path)==m  # failed write left it intact

def bad_markers(m):
    yield 'corrupt',b'{not json'
    yield 'list',json.dumps([m]).encode()
    yield 'oversize',json.dumps(dict(m,pad='x'*5000)).encode()
    yield 'empty',b''
    for k,v in (('project_id','987654321'),('project_id',True),('project_id',1.0),
                ('created_timestamp',True),('created_timestamp','1'),
                ('created_timestamp',0),('project_name',''),('project_name',5),
                ('reason','other'),('cleared_at',None),('print_status',None)):
        yield f'{k}={v!r}',json.dumps(dict(m,**{k:v})).encode()
    for k in ('project_name','project_id','created_timestamp','reason'):
        yield f'missing {k}',json.dumps({x:y for x,y in m.items() if x!=k}).encode()

def test_bad_markers_read_none_and_zombie_stays_stale(tmp_path):
    now=time.time();p=zprinter(now=now);m=marker_for(p,now)
    folder=tmp_path/'forgemind_receipts';folder.mkdir()
    path=folder/'zombie_cleared.json'
    assert zombie.read_cleared(tmp_path) is None  # missing
    for label,body in bad_markers(m):
        path.write_bytes(body)
        assert zombie.read_cleared(tmp_path) is None,label
    # Symlink to a perfectly valid marker: still refused.
    real=tmp_path/'real.json';real.write_text(json.dumps(m))
    path.unlink();path.symlink_to(real)
    assert zombie.read_cleared(tmp_path) is None
    assert state.printer_idle(p,zombie.read_cleared(tmp_path),now)[1]=='stale_downloading'
    # A bad in-memory marker is never a clear either.
    assert zombie.assess(p,dict(m,project_id=str(ZID)),now)['kind']=='stale'

# ---- service + HA harness (4, 5, 8 restart, 9, 10) ----
def call(hass,user='admin',parent=None,**data):
    c=SimpleNamespace(service='clear_zombie_job',data=data,
                      context=sb.ctx(user,parent))
    return hass.handlers['clear_zombie_job'](c)
def marker_file(base):return base/'forgemind_receipts'/'zombie_cleared.json'

def test_service_registered_and_status_shows_stale(tmp_path,monkeypatch):
    async def go():
        zombify(sb.Printer())  # sanity
        base,hass,printer,status,_=await sb.make(tmp_path,monkeypatch)
        assert 'clear_zombie_job' in hass.handlers
        zombify(printer);hass.data[sb.pkg.DOMAIN]['refresh_gate']()
        attrs=status.attributes()
        assert attrs['reason']=='stale_downloading' and attrs['color']=='red'
        assert attrs['display_label']=='Stale job' and ZJOB in attrs['message']
    run(go())

@pytest.mark.parametrize('name',sorted(BLOCKERS)+['young','offline'])
def test_service_refuses_blockers_no_marker(tmp_path,monkeypatch,name):
    async def go():
        base,hass,printer,status,_=await sb.make(tmp_path,monkeypatch)
        zombify(printer,age=300 if name=='young' else 2400)
        if name=='offline':printer.printer_online=False
        elif name in BLOCKERS:mutate(printer,BLOCKERS[name])
        with pytest.raises(sb.HomeAssistantError) as err:
            await call(hass,job_name=ZJOB,confirm='CLEAR')
        assert 'Nothing was changed' in str(err.value)
        assert not marker_file(base).exists()
        assert status.printer_idle is False
        assert printer._api_parent.sends==0 and printer._api_parent.uploads==0
    run(go())

def test_service_refuses_age_unknown_no_marker(tmp_path,monkeypatch):
    async def go():
        base,hass,printer,status,_=await sb.make(tmp_path,monkeypatch)
        zombify(printer)
        printer.latest_project.created_timestamp=None
        printer.latest_project_created_timestamp=None
        with pytest.raises(sb.HomeAssistantError):
            await call(hass,job_name=ZJOB,confirm='CLEAR')
        assert not marker_file(base).exists()
    run(go())

def test_service_refuses_wrong_name_confirm_admin_nothing(tmp_path,monkeypatch):
    async def go():
        base,hass,printer,status,_=await sb.make(tmp_path,monkeypatch)
        with pytest.raises(sb.HomeAssistantError) as err:  # idle printer
            await call(hass,job_name=ZJOB,confirm='CLEAR')
        assert 'nothing to clear' in str(err.value)
        zombify(printer)
        for name in ('ForgeMind_deadbee0','forgemind_deadbeef',' '+ZJOB,'',None):
            with pytest.raises(sb.HomeAssistantError):
                await call(hass,job_name=name,confirm='CLEAR')
        with pytest.raises(sb.HomeAssistantError) as err:
            await call(hass,job_name='ForgeMind_other',confirm='CLEAR')
        assert 'does not match' in str(err.value)
        for confirm in ('clear','START','',None,'CLEAR '):
            with pytest.raises(sb.HomeAssistantError) as err:
                await call(hass,job_name=ZJOB,confirm=confirm)
            assert 'Type CLEAR' in str(err.value)
        for user,parent in (('plain',None),('system',None),('inactive',None),
                            ('admin','parent-1'),(None,None)):
            with pytest.raises(sb.HomeAssistantError) as err:
                await call(hass,user,parent,job_name=ZJOB,confirm='CLEAR')
            assert str(err.value)=='Direct administrator confirmation required'
        assert not marker_file(base).exists()
        assert status.printer_reason=='stale_downloading'
    run(go())

def test_service_refuses_while_locked(tmp_path,monkeypatch):
    async def go():
        base,hass,printer,status,_=await sb.make(tmp_path,monkeypatch)
        sb.stage(base,printer)
        printer.block=asyncio.Event();printer.entered=asyncio.Event()
        task=asyncio.create_task(sb.start(hass))
        await asyncio.wait_for(printer.entered.wait(),5)
        with pytest.raises(sb.HomeAssistantError) as err:
            await call(hass,job_name=ZJOB,confirm='CLEAR')
        assert 'Already in progress' in str(err.value)
        printer.block.set();await asyncio.wait_for(task,10)
        assert not marker_file(base).exists()
    run(go())

def test_end_to_end_stale_block_clear_recover_print(tmp_path,monkeypatch):
    async def go():
        base,hass,printer,status,_=await sb.make(tmp_path,monkeypatch)
        sb.stage(base,printer);zombify(printer)
        await hass.tick(None)
        assert status.state=='staged' and status.attributes()['start_available'] is False
        # Press anyway (stale snapshot / API): refused distinctly, nothing sent.
        with pytest.raises(sb.HomeAssistantError) as err:
            await sb.start(hass)
        assert 'Stale cloud job '+ZJOB in str(err.value)
        assert status.state=='blocked' and status.reason=='stale_downloading'
        assert printer._api_parent.sends==0
        assert not (base/'forgemind_consumed'/PID).exists()
        # Admin clears the exact job.
        hass.notifications.clear()
        await call(hass,job_name=ZJOB,confirm='CLEAR')
        m=json.loads(marker_file(base).read_text())
        assert (m['project_name'],m['project_id'],m['created_timestamp'])==(
            ZJOB,ZID,printer.latest_project.created_timestamp)
        assert printer._api_parent.sends==0 and printer._api_parent.uploads==0
        title,message,_=hass.notifications[-1]
        assert title=='ForgeMind · Stale job cleared'
        assert 'Nothing was cancelled or sent' in message and 'Watch the printer' in message
        # Blocked staged print recovered inside its window: amber, Start ok.
        attrs=status.attributes()
        assert status.state=='staged' and attrs['start_available'] is True
        assert attrs['color']=='amber' and 'Warning: cleared stale job' in attrs['message']
        # Idempotent second clear: no error, reports already cleared.
        await call(hass,job_name=ZJOB,confirm='CLEAR')
        assert 'already cleared' in hass.notifications[-1][1]
        # The print itself: one send, verified as our job.
        await sb.start(hass)
        assert printer._api_parent.sends==1
        assert status.state=='accepted_verified'
        assert sb.receipt(base)['status']=='accepted_verified'
    run(go())

def test_restart_reload_and_tick_reload(tmp_path,monkeypatch):
    async def go():
        # Marker written before "HA restart": honoured at setup.
        p=zprinter();m=marker_for(p)
        zombie.write_cleared(tmp_path,m)
        orig=sb.Printer
        monkeypatch.setattr(sb,'Printer',lambda:zombify(orig(),
            created=m['created_timestamp']))
        base,hass,printer,status,_=await sb.make(tmp_path,monkeypatch)
        assert status.printer_idle is True and status.printer_reason=='zombie_cleared'
        # Corrupted externally: next tick reloads -> no clear -> stale.
        marker_file(base).write_text('{broken')
        await hass.tick(None)
        assert status.printer_idle is False and status.printer_reason=='stale_downloading'
        # Written externally again: next tick honours it.
        zombie.write_cleared(base,m)
        await hass.tick(None)
        assert status.printer_reason=='zombie_cleared'
        # Resurrection while staged: alarm, never auto-recovered.
        sb.stage(base,printer);await hass.tick(None)
        printer.latest_project_target_hotbed_temp=60
        hass.coordinator.listeners[0]()
        attrs=status.attributes()
        assert attrs['display_label']=='Zombie alarm' and attrs['color']=='red'
        assert attrs['start_available'] is False
        with pytest.raises(sb.HomeAssistantError) as err:
            await sb.start(hass)
        assert 'ALARM' in str(err.value)
        assert status.reason=='zombie_resurrected' and printer._api_parent.sends==0
        printer.latest_project_target_hotbed_temp=0
        hass.coordinator.listeners[0]()
        assert status.state=='blocked' and status.attributes()['start_available'] is False
        # A different job_name never matches the current (cleared) job.
        with pytest.raises(sb.HomeAssistantError):
            await call(hass,job_name='ForgeMind_other',confirm='CLEAR')
    run(go())

def test_service_refuses_resurrected(tmp_path,monkeypatch):
    async def go():
        base,hass,printer,status,_=await sb.make(tmp_path,monkeypatch)
        zombify(printer)
        await call(hass,job_name=ZJOB,confirm='CLEAR')
        before=marker_file(base).read_bytes()
        printer.latest_project_progress_percentage=4
        with pytest.raises(sb.HomeAssistantError) as err:
            await call(hass,job_name=ZJOB,confirm='CLEAR')
        assert str(err.value).startswith('ALARM')
        assert marker_file(base).read_bytes()==before
        assert status.printer_reason=='zombie_resurrected'
    run(go())

def test_new_job_after_clear_blocks_press(tmp_path,monkeypatch):
    async def go():
        base,hass,printer,status,_=await sb.make(tmp_path,monkeypatch)
        zombify(printer)
        await call(hass,job_name=ZJOB,confirm='CLEAR')
        sb.stage(base,printer);await hass.tick(None)
        assert status.attributes()['start_available'] is True
        zombify(printer,name='Someone_else',id=ZID+7,progress=12,nozzle=210,
                status='printing')
        printer.is_busy=True;printer.is_available=False
        hass.coordinator.listeners[0]()
        attrs=status.attributes()
        assert attrs['start_available'] is False and attrs['reason']=='printer_busy'
        with pytest.raises(sb.HomeAssistantError):
            await sb.start(hass)
        # classify_printer keeps its pre-1.5.0 order (is_available before busy).
        assert status.reason in ('printer_busy','printer_unavailable')
        assert printer._api_parent.sends==0
    run(go())
