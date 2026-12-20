"""Pure tests for state.py: status object, messages, consumed/printer
classification, staged scan, the 15 s tick transitions, and the v1.4.0
Start-button gate (staged-ready AND printer-idle availability, colour,
gate-adjusted message, blocked recovery). No HA needed.
"""
import json,sys,time
from pathlib import Path
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parent.parent/'custom_components'/'forgemind'))
import state
from state import (Status,apply_tick,classify_consumed,classify_printer,
                   printer_idle,gate_info,start_available,status_color)

PID='ab'*16;RID='cd'*16;RID2='ef'*16;PID2='12'*16
NOW=1_800_000_000.0

def req(rid=RID,pid=PID,created=NOW-60,slot=2):
    return dict(request_id=rid,plate_id=pid,slot=slot,created=created,
                toolpath_sha256='a'*64,preview_sha256='b'*64)
def info(r=None,consumed=False,receipt_status=None,sent_at=None):
    r=r or req()
    return dict(request=r,code=r['request_id'][:12]+'-'+'a'*12,slot=r['slot'],
                consumed=consumed,receipt_status=receipt_status,sent_at=sent_at)

# ---- Status object ----
def test_status_initial_idle_and_attributes():
    s=Status(now=NOW)
    assert s.state=='idle' and s.reason=='idle'
    a=s.attributes(now=NOW)
    assert set(a)=={'message','reason','slot','grams','plate_id','staged_at',
                    'expires_at','seconds_left','updated_at',
                    'start_available','color','display_label','printer_idle',
                    'printer_reason'}
    assert a['seconds_left'] is None and a['slot'] is None
    assert 'request_id' not in a
    # No staged print, gate not yet checked: Start greyed, colour grey.
    assert a['start_available'] is False and a['color']=='grey'
    assert a['printer_idle'] is None and a['printer_reason'] is None

def test_status_set_fields_keep_and_clear_and_seconds_left():
    s=Status(now=NOW)
    s.set('staged','ready','staged',slot=2,grams=3.5,plate_id=PID,
          request_id=RID,staged_at=NOW-60,expires_at=NOW+540,now=NOW)
    assert s.attributes(now=NOW+40)['seconds_left']==500
    assert s.attributes(now=NOW+9999)['seconds_left']==0
    s.set('preflight','checking','preflight',now=NOW+1)  # fields kept
    assert (s.slot,s.grams,s.plate_id,s.request_id)==(2,3.5,PID,RID)
    s.set('idle','gone','staged_expired',slot=None,grams=None,plate_id=None,
          request_id=None,staged_at=None,expires_at=None,now=NOW+2)
    assert s.slot is None and s.attributes(now=NOW)['seconds_left'] is None

def test_status_rejects_unknown_state():
    with pytest.raises(ValueError):Status(now=NOW).set('bogus','m','r')

def test_status_listeners_notified_and_broken_listener_swallowed(caplog):
    s=Status(now=NOW);seen=[]
    def bad():raise RuntimeError('sensor write failed')
    s.register(bad);unregister=s.register(lambda:seen.append(s.state))
    with caplog.at_level('ERROR',logger='state'):
        s.set('preflight','checking','preflight',now=NOW)  # must not raise
    assert seen==['preflight']
    # Swallowed, but logged: a broken sensor must be diagnosable.
    assert 'status listener failed' in caplog.text
    assert 'sensor write failed' in caplog.text
    unregister();s.touch(now=NOW+1)
    assert seen==['preflight']

def test_status_generation_increments_on_set_and_touch():
    # The tick stale-scan guard compares generation across its scan.
    s=Status(now=NOW);assert s.generation==0
    s.set('staged','ready','staged',now=NOW);assert s.generation==1
    s.touch(now=NOW+1);assert s.generation==2
    s.set('preflight','checking','preflight',now=NOW+2)
    assert s.generation==3
    assert 'generation' not in s.attributes(now=NOW)

# ---- messages ----
def test_already_submitted_message_has_job_time_and_do_not_press():
    sent=time.mktime((2026,12,17,16,16,49,0,0,-1))
    m=state.already_submitted_message(PID,sent)
    hhmm=time.strftime('%H:%M %Z',time.localtime(sent))
    assert m==f'Already submitted — job ForgeMind_{PID} was sent at {hhmm}. Do not press again.'
    assert '16:16' in m
    assert 'was sent. Do not press again.' in state.already_submitted_message(PID,None)

def test_distinct_messages():
    msgs=[state.no_staged_message(),state.expired_message(),state.admin_message(),
          state.version_message('9.9.9','2.9.12'),state.declined_message(),
          state.in_progress_message('sending'),state.uncertain_message(PID)]
    assert len(set(msgs))==len(msgs)
    assert all('Blocked' not in m for m in msgs)
    assert state.expired_message()=='Staged print expired — ask your agent to re-stage'
    assert 'Already in progress: sending…' in state.in_progress_message('sending')

# ---- classify_consumed ----
@pytest.mark.parametrize('receipt,expected_state,expected_reason',[
    ('accepted_verified','already_submitted','already_submitted'),
    ('accepted','already_submitted','already_submitted'),
    ('declined','declined','declined'),
    ('uncertain','uncertain','already_uncertain'),
    ('submitting','uncertain','consumed_unfinished'),
    ('sent','uncertain','consumed_unfinished'),
    ('preflight_ok','uncertain','consumed_unknown'),
    (None,'uncertain','consumed_unknown'),
    ('weird','uncertain','consumed_unknown'),
])
def test_classify_consumed(receipt,expected_state,expected_reason):
    st,reason,msg=classify_consumed(receipt,PID,NOW)
    assert (st,reason)==(expected_state,expected_reason)
    assert msg

# ---- classify_printer ----
class Spool:
    def __init__(self):self.spool_present=True;self.edit_status=0;self.material_type='PLA'
class Box:
    def __init__(self):self.box_id=0;self.slots=[Spool() for _ in range(4)]
class Printer:
    def __init__(self):
        self.printer_online=True;self.is_available=True;self.is_busy=False
        self.latest_project_print_in_progress=False
        self.latest_project_print_is_paused=False
        self.connected_ace_units=1;self.primary_multi_color_box=Box()

def test_classify_printer_ready_is_none():
    assert classify_printer(Printer(),2) is None

@pytest.mark.parametrize('mutate,reason',[
    (lambda p:setattr(p,'printer_online',False),'printer_offline'),
    (lambda p:setattr(p,'is_available',False),'printer_unavailable'),
    (lambda p:setattr(p,'is_busy',True),'printer_busy'),
    (lambda p:setattr(p,'latest_project_print_in_progress',True),'printer_busy'),
    (lambda p:setattr(p,'latest_project_print_is_paused',True),'printer_busy'),
    (lambda p:setattr(p,'connected_ace_units',0),'ace_check_failed'),
    (lambda p:setattr(p,'connected_ace_units',2),'ace_check_failed'),
    (lambda p:setattr(p.primary_multi_color_box,'box_id',1),'ace_check_failed'),
    (lambda p:setattr(p.primary_multi_color_box.slots[1],'spool_present',False),'ace_slot_empty'),
    (lambda p:setattr(p.primary_multi_color_box.slots[1],'edit_status',7),'ace_slot_not_ready'),
    (lambda p:setattr(p.primary_multi_color_box.slots[1],'material_type','PETG'),'ace_material'),
    (lambda p:setattr(p.primary_multi_color_box.slots[1],'material_type',None),'ace_material'),
])
def test_classify_printer_distinct_reasons(mutate,reason):
    p=Printer();mutate(p)
    got=classify_printer(p,2)
    assert got[0]==reason and 'No order sent' in got[1]

def test_classify_printer_broken_attrs_fail_closed():
    assert classify_printer(object(),2)[0]=='printer_check_failed'

# ---- scan_latest / consumed_info / find_by_code ----
def write_req(base,r):
    (base/'forgemind_requests').mkdir(exist_ok=True)
    (base/'forgemind_requests'/(r['request_id']+'.json')).write_text(json.dumps(r))
def consume(base,r,receipt_status=None,sent_at=None,marker=None):
    (base/'forgemind_consumed').mkdir(exist_ok=True)
    (base/'forgemind_consumed'/r['plate_id']).write_text(marker or r['request_id'])
    if receipt_status:
        (base/'forgemind_receipts').mkdir(exist_ok=True)
        body=dict(status=receipt_status,at=NOW,request_id=r['request_id'],
                  plate_id=r['plate_id'])
        if sent_at is not None:body['sent_at']=sent_at
        (base/'forgemind_receipts'/(r['request_id']+'.json')).write_text(json.dumps(body))

def test_scan_latest_none_when_empty_or_stale_or_before_start(tmp_path):
    assert state.scan_latest(tmp_path,NOW-3600,now=NOW) is None
    write_req(tmp_path,req(created=NOW-601))
    assert state.scan_latest(tmp_path,NOW-3600,now=NOW) is None
    write_req(tmp_path,req(rid=RID2,pid=PID2,created=NOW-60))
    assert state.scan_latest(tmp_path,NOW-30,now=NOW) is None  # before HA start

def test_scan_latest_picks_newest_and_reports_consumed(tmp_path):
    old=req(created=NOW-300);new=req(rid=RID2,pid=PID2,created=NOW-60)
    write_req(tmp_path,old);write_req(tmp_path,new)
    got=state.scan_latest(tmp_path,NOW-3600,now=NOW)
    assert got['request']['request_id']==RID2 and got['consumed'] is False
    assert got['code']==RID2[:12]+'-'+'a'*12 and got['slot']==2
    consume(tmp_path,new,'accepted_verified',sent_at=NOW-30)
    got=state.scan_latest(tmp_path,NOW-3600,now=NOW)
    # Consumed newest is returned, never falls through to the older request.
    assert got['request']['request_id']==RID2 and got['consumed'] is True
    assert got['receipt_status']=='accepted_verified' and got['sent_at']==NOW-30

def test_scan_latest_skips_malformed(tmp_path):
    (tmp_path/'forgemind_requests').mkdir()
    (tmp_path/'forgemind_requests'/(RID+'.json')).write_text('{"request_id": 1}')
    (tmp_path/'forgemind_requests'/(RID2+'.json')).write_text('not json')
    write_req(tmp_path,req(rid='12'*16,pid='34'*16,created=NOW-60,slot=9))
    assert state.scan_latest(tmp_path,NOW-3600,now=NOW) is None

def test_consumed_info_mismatch_is_uncertain(tmp_path):
    r=req();write_req(tmp_path,r)
    assert state.consumed_info(tmp_path,r)==(False,None,None)
    consume(tmp_path,r,'accepted_verified',marker='ff'*16)
    assert state.consumed_info(tmp_path,r)==(True,None,None)

def test_consumed_info_dangling_symlink_marker_is_consumed(tmp_path):
    r=req();write_req(tmp_path,r)
    (tmp_path/'forgemind_consumed').mkdir()
    # Dangling symlink: exists() is False, but a marker is present.
    (tmp_path/'forgemind_consumed'/r['plate_id']).symlink_to(
        tmp_path/'forgemind_consumed'/'nonexistent-target')
    assert not (tmp_path/'forgemind_consumed'/r['plate_id']).exists()
    assert state.consumed_info(tmp_path,r)==(True,None,None)
    got=state.scan_latest(tmp_path,NOW-3600,now=NOW)
    assert got['consumed'] is True and got['receipt_status'] is None
    assert classify_consumed(got['receipt_status'],PID)[0]=='uncertain'

def test_find_by_code_any_age(tmp_path):
    r=req(created=NOW-99999);write_req(tmp_path,r)
    got=state.find_by_code(tmp_path,RID[:12]+'-'+'a'*12,2)
    assert got['request']['request_id']==RID
    assert state.find_by_code(tmp_path,RID[:12]+'-'+'a'*12,3) is None
    assert state.find_by_code(tmp_path,'bogus',2) is None

# ---- apply_tick ----
def staged_status(r=None,grams=3.5):
    r=r or req();s=Status(now=NOW)
    s.set('staged',state.staged_message(grams,r['slot']),'staged',slot=r['slot'],
          grams=grams,plate_id=r['plate_id'],request_id=r['request_id'],
          staged_at=r['created'],expires_at=r['created']+600,now=NOW)
    return s

def test_tick_idle_to_staged_with_grams_and_expiry():
    s=Status(now=NOW)
    assert apply_tick(s,info(),{RID:3.5},now=NOW)=='staged'
    assert s.state=='staged' and s.grams==3.5 and s.slot==2
    assert s.expires_at==NOW-60+600 and 'Start print (bed clear)' in s.message

def test_tick_staged_refresh_then_expire_to_idle():
    s=staged_status()
    assert apply_tick(s,info(),{RID:3.5},now=NOW+15)=='refresh'
    assert s.state=='staged'
    assert apply_tick(s,None,{},now=NOW+541)=='expire'
    assert s.state=='idle' and s.reason=='staged_expired'
    assert s.message=='Staged print expired — ask your agent to re-stage'
    assert s.plate_id is None and s.grams is None

def test_tick_never_clobbers_in_progress():
    for phase in state.IN_PROGRESS:
        s=staged_status();s.set(phase,'working',phase,now=NOW)
        assert apply_tick(s,info(req(rid=RID2,pid=PID2)),{RID2:1.0},now=NOW) is None
        assert s.state==phase and s.request_id==RID

def test_tick_final_kept_until_new_staged_appears():
    s=staged_status()
    s.set('accepted_verified','done','accepted_verified',now=NOW)
    consumed=info(consumed=True,receipt_status='accepted_verified',sent_at=NOW)
    assert apply_tick(s,consumed,{},now=NOW+15) is None
    assert s.state=='accepted_verified'
    new=info(req(rid=RID2,pid=PID2,created=NOW+20))
    assert apply_tick(s,new,{RID2:2.0},now=NOW+20)=='staged'
    assert s.plate_id==PID2 and s.grams==2.0

def test_tick_blocked_same_request_kept_new_request_promoted():
    s=staged_status()
    s.set('blocked','Printer appears busy','printer_busy',now=NOW)
    assert apply_tick(s,info(),{RID:3.5},now=NOW+15) is None
    assert s.state=='blocked' and s.reason=='printer_busy'
    new=info(req(rid=RID2,pid=PID2,created=NOW+20))
    assert apply_tick(s,new,{RID2:2.0},now=NOW+20)=='staged'

def test_tick_staged_consumed_externally_becomes_already_submitted():
    s=staged_status()
    consumed=info(consumed=True,receipt_status='accepted',sent_at=NOW)
    assert apply_tick(s,consumed,{},now=NOW+15)=='consumed'
    assert s.state=='already_submitted'

def test_tick_idle_ignores_consumed_and_nothing():
    s=Status(now=NOW)
    assert apply_tick(s,info(consumed=True,receipt_status='accepted'),{},now=NOW) is None
    assert apply_tick(s,None,{},now=NOW) is None
    assert s.state=='idle' and s.reason=='idle'

# ---- Start-button gate (v1.4.0) ----
def gated(state_name='staged',reason='staged',idle=True,printer_reason=None,
          expires=NOW+540,request_id=RID):
    s=Status(now=NOW)
    s.set(state_name,'stored message',reason,slot=2,grams=3.5,plate_id=PID,
          request_id=request_id,staged_at=NOW-60,expires_at=expires,now=NOW)
    s.printer_idle=idle;s.printer_reason=printer_reason
    s.printer_message=('Printer is printing another job — Start is '
                       'unavailable until it is idle.'
                       if printer_reason=='printer_busy' else
                       'Printer appears offline — Start is unavailable.'
                       if printer_reason=='printer_offline' else None)
    return s

def test_printer_idle_definition_and_busy_before_unavailable():
    assert printer_idle(Printer())==(True,None,None)
    assert printer_idle(None)[1]=='printer_not_found'
    assert printer_idle(object())[1]=='printer_unknown'
    p=Printer();p.printer_online=False
    assert printer_idle(p)[1]=='printer_offline'
    # Real printer while printing: is_available False AND is_busy True.
    # Must read as busy/printing, not merely unavailable.
    p=Printer();p.is_available=False;p.is_busy=True
    idle,reason,message=printer_idle(p)
    assert idle is False and reason=='printer_busy' and 'printing' in message
    p=Printer();p.is_available=False
    p.latest_project_print_is_paused=True
    assert printer_idle(p)[1]=='printer_busy'
    p=Printer();p.latest_project_print_in_progress=True
    assert printer_idle(p)[1]=='printer_busy'
    p=Printer();p.is_available=False
    assert printer_idle(p)[1]=='printer_unavailable'
    # No latest project (None flags) still counts idle, as in engine.check.
    p=Printer();p.latest_project_print_in_progress=None
    p.latest_project_print_is_paused=None
    assert printer_idle(p)[0] is True

def test_gate_available_only_staged_ready_and_idle():
    assert start_available(gated(),now=NOW) is True
    assert start_available(gated(reason='preflight_ok'),now=NOW) is True
    # Printer not idle / not yet checked.
    assert start_available(gated(idle=False,printer_reason='printer_busy'),now=NOW) is False
    assert start_available(gated(idle=False,printer_reason='printer_offline'),now=NOW) is False
    assert start_available(gated(idle=None),now=NOW) is False
    # Expired, or no request behind the staged state.
    assert start_available(gated(expires=NOW-1),now=NOW) is False
    assert start_available(gated(request_id=None),now=NOW) is False
    # Every other state is unavailable even with the printer idle:
    # printing phases, no staged, blocked, final, declined, uncertain.
    for name in ('idle','preflight','sending','verifying','blocked',
                 'accepted','accepted_verified','uncertain',
                 'already_submitted','declined'):
        s=gated(state_name=name,reason=name)
        assert start_available(s,now=NOW) is False,name
        assert gate_info(s,now=NOW)['available'] is False,name

@pytest.mark.parametrize('state_name,reason,idle,printer_reason,available,color',[
    ('staged','staged',True,None,True,'green'),          # ready
    ('accepted','accepted',True,None,False,'green'),     # accepted
    ('accepted_verified','accepted_verified',True,None,False,'green'),
    ('preflight','preflight',True,None,False,'amber'),
    ('sending','sending',False,'printer_busy',False,'amber'),
    ('verifying','verifying',False,'printer_busy',False,'amber'),
    ('staged','staged',False,'printer_busy',False,'amber'),   # printing
    ('idle','idle',False,'printer_busy',False,'amber'),       # printing, no job staged
    ('accepted_verified','accepted_verified',False,'printer_busy',False,'amber'),
    ('already_submitted','already_submitted',True,None,False,'amber'),
    ('blocked','printer_busy',False,'printer_busy',False,'red'),
    ('blocked','ace_slot_empty',True,None,False,'red'),
    ('uncertain','uncertain',False,'printer_busy',False,'red'),
    ('staged','staged',False,'printer_offline',False,'red'),
    ('staged','staged',False,'printer_unavailable',False,'red'),
    ('staged','staged',False,'printer_unknown',False,'red'),
    ('staged','staged',None,None,False,'grey'),          # still checking
    ('idle','idle',True,None,False,'grey'),              # no job
    ('idle','staged_expired',True,None,False,'grey'),    # expired
    ('idle','idle',False,'printer_offline',False,'grey'),
    ('declined','declined',True,None,False,'grey'),
])
def test_status_color_mapping(state_name,reason,idle,printer_reason,available,color):
    assert status_color(state_name,reason,idle,printer_reason,available)==color
    s=gated(state_name=state_name,reason=reason,idle=idle,
            printer_reason=printer_reason)
    gate=gate_info(s,now=NOW)
    assert gate['color']==color and gate['available'] is available

def test_gate_message_explains_why_start_greyed():
    s=gated(idle=False,printer_reason='printer_busy')
    gate=gate_info(s,now=NOW)
    assert gate['reason']=='printer_busy'
    assert 'Staged print ready: 3.5 g PLA, ACE slot 2.' in gate['message']
    assert 'Start is unavailable until it is idle' in gate['message']
    assert s.attributes(now=NOW)['message']==gate['message']
    s=gated(idle=False,printer_reason='printer_offline')
    assert 'appears offline' in gate_info(s,now=NOW)['message']
    s=gated(expires=NOW-5)
    gate=gate_info(s,now=NOW)
    assert gate['reason']=='staged_expired' and 'expired' in gate['message']
    s=gated(idle=None)
    assert 'Checking the printer' in gate_info(s,now=NOW)['message']
    # Idle + printing: amber, message says printing and no staged print.
    s=gated(state_name='idle',reason='idle',idle=False,
            printer_reason='printer_busy')
    s.message=state.idle_message()
    gate=gate_info(s,now=NOW)
    assert gate['color']=='amber'
    assert gate['message'].startswith('Printer is printing. No staged print')
    # Blocked by a busy printer: current cause + recovery promise.
    s=gated(state_name='blocked',reason='printer_unavailable',idle=False,
            printer_reason='printer_busy')
    gate=gate_info(s,now=NOW)
    assert gate['color']=='red' and 'printing another job' in gate['message']
    assert 'No order was sent' in gate['message']

def test_apply_printer_gate_notifies_only_on_change():
    s=Status(now=NOW);seen=[]
    s.register(lambda:seen.append((s.printer_idle,s.printer_reason)))
    assert s.apply_printer_gate(True,None,None,now=NOW)=='gate'
    assert s.apply_printer_gate(True,None,None,now=NOW+1) is None
    assert s.apply_printer_gate(False,'printer_busy','busy',now=NOW+2)=='gate'
    assert seen==[(True,None),(False,'printer_busy')]
    # Snapshot moves during in-progress/final without clobbering them.
    s.set('sending','Sending…','sending',now=NOW+3)
    assert s.apply_printer_gate(True,None,None,now=NOW+4)=='gate'
    assert s.state=='sending' and s.message=='Sending…'

def test_blocked_recovers_to_staged_when_cause_clears():
    s=gated(state_name='blocked',reason='printer_busy',idle=False,
            printer_reason='printer_busy')
    assert s.apply_printer_gate(False,'printer_busy','busy',now=NOW) is None
    assert s.state=='blocked' and not start_available(s,now=NOW)
    assert s.apply_printer_gate(True,None,None,now=NOW+10)=='recovered'
    assert s.state=='staged' and s.reason=='staged'
    assert 'press Start print (bed clear)' in s.message
    assert start_available(s,now=NOW+10) is True
    # ACE-blocked needs the slot to actually check out.
    s=gated(state_name='blocked',reason='ace_slot_empty',idle=True)
    assert s.apply_printer_gate(True,None,None,ace_ok=False,now=NOW) is None
    assert s.apply_printer_gate(True,None,None,ace_ok=None,now=NOW) is None
    assert s.state=='blocked'
    assert s.apply_printer_gate(True,None,None,ace_ok=True,now=NOW)=='recovered'
    # Non-recoverable blocked and expired blocked never recover.
    s=gated(state_name='blocked',reason='version_pin',idle=False,
            printer_reason='printer_busy')
    s.apply_printer_gate(True,None,None,now=NOW)
    assert s.state=='blocked'
    s=gated(state_name='blocked',reason='printer_busy',idle=False,
            printer_reason='printer_busy',expires=NOW+10)
    s.apply_printer_gate(True,None,None,now=NOW+11)
    assert s.state=='blocked' and not start_available(s,now=NOW+11)

def test_tick_blocked_expires_instead_of_sitting_blocked():
    s=gated(state_name='blocked',reason='printer_busy',idle=False,
            printer_reason='printer_busy')
    # Still inside the window, same fresh request: verdict kept.
    assert apply_tick(s,info(),{RID:3.5},now=NOW+15) is None
    assert s.state=='blocked'
    # Window lapsed unconsumed: idle + expired explanation, fields clear.
    assert apply_tick(s,None,{},now=NOW+541)=='expire'
    assert s.state=='idle' and s.reason=='staged_expired'
    assert s.message=='Staged print expired — ask your agent to re-stage'
    assert s.request_id is None and s.plate_id is None


# ---- display_label (2026-12-17: header said Idle while printing) ----
@pytest.mark.parametrize('state_name,reason,idle,printer_reason,label',[
    ('idle','idle',False,'printer_busy','Printing'),
    ('staged','staged',False,'printer_busy','Printing'),
    ('accepted_verified','accepted_verified',False,'printer_busy','Printing'),
    ('staged','staged',True,None,'Ready'),
    ('idle','idle',True,None,'Idle'),
    ('idle','idle',False,'printer_offline','Offline'),
    ('blocked','printer_busy',False,'printer_busy','Blocked'),
    ('uncertain','uncertain',False,'printer_busy','Uncertain'),
    ('preflight','preflight',True,None,'Preflight'),
    ('sending','sending',False,'printer_busy','Sending'),
    ('staged','staged',False,'printer_offline','Staged'),
    ('declined','declined',True,None,'Declined'),
])
def test_display_label(state_name,reason,idle,printer_reason,label):
    s=gated(state_name=state_name,reason=reason,idle=idle,
            printer_reason=printer_reason)
    assert gate_info(s,now=NOW)['display_label']==label
    assert s.attributes(now=NOW)['display_label']==label

def test_display_label_paused():
    s=gated(state_name='idle',reason='idle',idle=False,
            printer_reason='printer_busy')
    s.printer_message=('Printer is paused on another job — Start is '
                       'unavailable until it is idle.')
    assert gate_info(s,now=NOW)['display_label']=='Paused'
