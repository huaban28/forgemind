"""Step 1 tests for engine.transmit / engine.verify / engine.receipt.

Plain pytest, no plugins: async code runs via asyncio.run. Imports engine.py
from this directory directly (no Home Assistant needed). Python 3.11+.
"""
import asyncio,json,os,stat,sys,time
from pathlib import Path
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parent.parent/'custom_components'/'forgemind'))
import engine

PID='ab'*16
RID='cd'*16

class Spool:
    def __init__(self,mat='PLA'):self.spool_present=True;self.edit_status=0;self.material_type=mat
class Box:
    def __init__(self):self.box_id=0;self.slots=[Spool() for _ in range(4)]
class Mapping:
    def __init__(self,i,data=None):self.spool_index=i;self.paint_index=0;self._d=data or {'s':i}
    def as_box_mapping_data(self):return self._d
class Project:
    def __init__(self,name):self.name=name
class Req:
    def __init__(self,**kw):self.kw=kw

class Api:
    def __init__(self):
        self._lan_client=None;self.uploads=0;self.sends=0
        self.upload_result=42;self.send_result='msg-1';self.send_exc=None;self.send_hang=False
    async def upload_file_to_cloud(self,file_name,file_bytes,temp_file):
        self.uploads+=1;self.uploaded=(file_name,file_bytes,temp_file);return self.upload_result
    async def _send_order_start_print(self,printer,print_request,ams_box_mapping):
        self.sends+=1;self.request=print_request
        if self.send_hang:await asyncio.sleep(3600)
        if self.send_exc:raise self.send_exc
        return self.send_result

class Printer:
    """Idle, ready printer. `script` is a list of per-update actions used by
    verify tests: a dict of attributes to set, an Exception to raise, or
    'hang' to block forever. Once exhausted, the last state stays."""
    def __init__(self,script=None):
        self._api_parent=Api();self.id='p1'
        self.printer_online=True;self.is_available=True;self.is_busy=False
        self.latest_project_print_in_progress=False;self.latest_project_print_is_paused=False
        self.latest_project=Project('Older_print')
        self.connected_ace_units=1;self.primary_multi_color_box=Box()
        self.script=list(script or []);self.updates=0;self.drift=False
    async def update_info_from_api(self,with_project=False):
        self.updates+=1
        if self.script:
            step=self.script.pop(0)
            if step=='hang':await asyncio.sleep(3600)
            if isinstance(step,Exception):raise step
            for k,v in step.items():setattr(self,k,v)
    def build_mapping_for_material_list(self,slot_index_list,material_list):
        i=slot_index_list[0]
        return [Mapping(i,{'s':i,'u':self.updates} if self.drift else None)]

def req(age=0):return dict(request_id=RID,plate_id=PID,slot=2,created=time.time()-age)
def run(coro):return asyncio.run(coro)
def tx(p,r=None,**kw):return run(engine.transmit(p,r or req(),b'G1',3.5,Req,**kw))
def vf(p,msgid,window=0.4,interval=0.01,poll_timeout=0.05):
    return run(engine.verify(p,req(),msgid,window=window,interval=interval,poll_timeout=poll_timeout))
OURS=dict(latest_project=Project('ForgeMind_'+PID),latest_project_print_in_progress=True,is_busy=True)
FOREIGN=dict(latest_project=Project('Someone_else'),latest_project_print_in_progress=True,is_busy=True)

# ---- transmit ----
def test_transmit_returns_dict_with_str_msgid():
    p=Printer();p._api_parent.send_result='  msg-9 \n'
    out=tx(p)
    assert set(out)=={'file_id','msgid','sent_at'}
    assert out['file_id']==42 and out['msgid']=='msg-9' and isinstance(out['sent_at'],float)
    assert abs(out['sent_at']-time.time())<5
    a=p._api_parent
    assert a.sends==1 and a.uploads==1
    assert a.uploaded==('ForgeMind_'+PID+'.gcode',b'G1',True)
    assert a.request.kw==dict(file_id=42,is_delete_file=True)

@pytest.mark.parametrize('ret',[None,'','   ',123])
def test_transmit_returns_none_msgid(ret):
    p=Printer();p._api_parent.send_result=ret
    out=tx(p)
    assert out['msgid'] is None and out['file_id']==42 and p._api_parent.sends==1

@pytest.mark.parametrize('exc',[RuntimeError('boom'),ValueError('x'),ConnectionError('down')])
def test_send_failure_raises_after_exactly_one_send(exc):
    p=Printer();p._api_parent.send_exc=exc
    with pytest.raises(type(exc)):tx(p)
    assert p._api_parent.sends==1

@pytest.mark.parametrize('fid',[0,-1,None,'42',4.2,True])
def test_bad_upload_blocks_send(fid):
    p=Printer();p._api_parent.upload_result=fid
    with pytest.raises(ValueError):tx(p)
    assert p._api_parent.sends==0

def test_lan_client_blocks_before_upload():
    p=Printer();p._api_parent._lan_client=object()
    with pytest.raises(ValueError):tx(p)
    assert p._api_parent.uploads==0 and p._api_parent.sends==0

def test_stale_request_blocks():
    p=Printer()
    with pytest.raises(ValueError):tx(p,req(age=700))
    assert p._api_parent.uploads==0 and p._api_parent.sends==0

@pytest.mark.parametrize('attr,val',[('printer_online',False),('is_available',False),('is_busy',True),
    ('latest_project_print_in_progress',True),('latest_project_print_is_paused',True),('connected_ace_units',2)])
def test_offline_or_busy_blocks(attr,val):
    p=Printer();setattr(p,attr,val)
    with pytest.raises(ValueError):tx(p)
    assert p._api_parent.uploads==0 and p._api_parent.sends==0

def test_printer_goes_offline_after_upload_blocks_send():
    p=Printer(script=[{},{'printer_online':False}])
    with pytest.raises(ValueError):tx(p)
    assert p._api_parent.uploads==1 and p._api_parent.sends==0

def test_mapping_drift_blocks_send():
    p=Printer();p.drift=True
    with pytest.raises(ValueError):tx(p)
    assert p._api_parent.sends==0

def test_send_hang_times_out_after_one_send():
    p=Printer();p._api_parent.send_hang=True
    t=time.monotonic()
    with pytest.raises(TimeoutError):tx(p,send_timeout=0.1)
    assert time.monotonic()-t<2 and p._api_parent.sends==1

# ---- verify ----
@pytest.mark.parametrize('msgid',['msg-1',None])
def test_job_visible_is_accepted_verified(msgid):
    p=Printer(script=[{},{},OURS])
    out=vf(p,msgid)
    assert out['status']=='accepted_verified' and out['project']=='ForgeMind_'+PID and out['polls']==3

def test_our_project_visible_while_preparing_is_verified():
    p=Printer(script=[dict(latest_project=Project('ForgeMind_'+PID),is_busy=True)])
    assert vf(p,None)['status']=='accepted_verified'

def test_msgid_no_job_is_accepted_and_bounded():
    p=Printer()
    t=time.monotonic()
    out=vf(p,'msg-1',window=0.3)
    assert out['status']=='accepted' and out['polls']>0 and out['errors']==0
    assert time.monotonic()-t<1.0

def test_none_no_job_is_uncertain():
    out=vf(Printer(),None)
    assert out['status']=='uncertain' and out['errors']==0 and out['polls']>0

@pytest.mark.parametrize('msgid',['msg-1',None])
def test_foreign_job_is_uncertain_immediately(msgid):
    p=Printer(script=[{},FOREIGN])
    out=vf(p,msgid,window=5)
    assert out['status']=='uncertain' and out['project']=='Someone_else' and out['polls']==2

def test_foreign_paused_is_uncertain():
    p=Printer(script=[dict(latest_project=Project('X'),latest_project_print_is_paused=True)])
    assert vf(p,'m')['status']=='uncertain'

def test_old_finished_project_is_not_foreign():
    p=Printer(script=[dict(latest_project=Project('Older_print'),is_busy=True)])
    out=vf(p,'m')
    assert out['status']=='accepted' and out['state_only'] is True

@pytest.mark.parametrize('msgid,status',[('m','accepted'),(None,'uncertain')])
def test_state_only_is_not_verification(msgid,status):
    p=Printer(script=[dict(latest_project=None,latest_project_print_in_progress=True,is_busy=True)])
    out=vf(p,msgid)
    assert out['status']==status and out['state_only'] is True and out['project'] is None

def test_poll_hang_is_counted_and_polling_continues():
    p=Printer(script=['hang',OURS])
    out=vf(p,'m',window=1.0,poll_timeout=0.05)
    assert out['status']=='accepted_verified' and out['errors']==1 and out['polls']==2

def test_poll_errors_counted():
    p=Printer(script=[RuntimeError('a'),ConnectionError('b'),OURS])
    out=vf(p,None)
    assert out['status']=='accepted_verified' and out['errors']==2 and out['polls']==3

@pytest.mark.parametrize('msgid',['msg-1',None])
def test_all_polls_fail_is_uncertain(msgid):
    p=Printer(script=[RuntimeError('x')]*1000)
    out=vf(p,msgid,window=0.3)
    assert out['status']=='uncertain' and out['polls']>0 and out['errors']==out['polls']

def test_all_polls_hang_is_uncertain_and_bounded():
    p=Printer(script=['hang']*1000)
    t=time.monotonic()
    out=vf(p,'m',window=0.4,interval=0.01,poll_timeout=0.1)
    assert out['status']=='uncertain' and out['errors']==out['polls']>0
    assert time.monotonic()-t<1.5

def test_verify_window_zero_is_uncertain():
    assert vf(Printer(script=[OURS]),'m',window=0)['status']=='uncertain'

# ---- receipt ----
def rbase(tmp_path):
    (tmp_path/'forgemind_receipts').mkdir();return tmp_path
def test_receipt_extra_fields_atomic(tmp_path):
    b=rbase(tmp_path);r=req()
    engine.receipt(b,r,'sent',file_id=42,msgid='m',sent_at=1.5)
    dest=b/'forgemind_receipts'/(RID+'.json')
    d=json.loads(dest.read_text())
    assert d['status']=='sent' and d['request_id']==RID and d['plate_id']==PID
    assert d['file_id']==42 and d['msgid']=='m' and d['sent_at']==1.5 and isinstance(d['at'],float)
    assert stat.S_IMODE(dest.stat().st_mode)==0o644
    assert sorted(p.name for p in (b/'forgemind_receipts').iterdir())==[RID+'.json']

def test_receipt_positional_calls_still_work(tmp_path):
    b=rbase(tmp_path)
    for s in ('declined','preflight_ok','uncertain'):
        engine.receipt(b,req(),s)
        d=json.loads((b/'forgemind_receipts'/(RID+'.json')).read_text())
        assert d['status']==s and set(d)=={'status','at','request_id','plate_id'}

def test_receipt_failed_serialization_leaves_previous_intact(tmp_path):
    b=rbase(tmp_path)
    engine.receipt(b,req(),'sent',msgid='m')
    with pytest.raises(TypeError):engine.receipt(b,req(),'accepted',bad=object())
    assert json.loads((b/'forgemind_receipts'/(RID+'.json')).read_text())['status']=='sent'
    assert not (b/'forgemind_receipts'/(RID+'.tmp')).exists()

def test_receipt_rejects_overriding_base_fields(tmp_path):
    with pytest.raises(TypeError):engine.receipt(rbase(tmp_path),req(),'sent',status='accepted')

def test_claim_still_writes_submitting(tmp_path):
    b=rbase(tmp_path)
    engine.claim(b,req())
    assert (b/'forgemind_consumed'/PID).read_text()==RID
    assert json.loads((b/'forgemind_receipts'/(RID+'.json')).read_text())['status']=='submitting'
    with pytest.raises(FileExistsError):engine.claim(b,req())

# ---- version pin ----
@pytest.mark.parametrize('content,ok,ver',[('{"version":"2.9.12"}',True,'2.9.12'),
    ('{"version":"2.9.13"}',False,'2.9.13'),('{"domain":"x"}',False,None),('not json',False,None),('[1]',False,None)])
def test_pinned_version(tmp_path,content,ok,ver):
    m=tmp_path/'manifest.json';m.write_text(content)
    assert engine.pinned_version(m)==(ok,ver)

def test_pinned_version_missing_or_symlink(tmp_path):
    assert engine.pinned_version(tmp_path/'nope.json')==(False,None)
    real=tmp_path/'real.json';real.write_text('{"version":"2.9.12"}')
    link=tmp_path/'link.json';os.symlink(real,link)
    assert engine.pinned_version(link)==(False,None)

def test_engine_has_no_homeassistant_import():
    src=(Path(engine.__file__)).read_text()
    assert 'homeassistant' not in src
