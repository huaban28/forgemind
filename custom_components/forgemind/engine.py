"""Single-job checks and transport. Never consume a previous review decision.

Step 1 (2026-12-17): transmit() sends exactly once and returns
dict(file_id,msgid,sent_at); verify() observes the printer for a bounded
window and classifies the outcome. No Home Assistant imports here.

v1.5.0 (2026-12-20, stale-job incident, see zombie.py): a cloud job
stuck downloading/checking at 0% with heaters off on an idle printer
blocked every print. check()/transmit()/verify() take the admin-cleared
marker (cleared=, data only): check() accepts an in-progress job ONLY
when zombie.assess() says it is exactly that cleared job instance and
it still meets every stale condition; stale (never cleared),
resurrected (the cleared job shows signs of life), any other busy job,
paused, offline or unavailable still refuse. There is no auto-clear and
no new cloud order. verify() treats the still-inert cleared zombie as
background (not a foreign running job) and keeps polling for ours; if
it comes alive during verify the outcome is uncertain.
"""
import asyncio,time,hashlib,re,json,os,stat,math
from pathlib import Path
try:
    from .zombie import assess
except ImportError:  # loaded top-level by the tests (impl/ on sys.path)
    from zombie import assess
PIN=os.environ.get('FORGEMIND_ANYCUBIC_VERSION','2.9.12')  # verified anycubic_cloud version; override only after re-verifying the transmit path
def require(condition):
    if not condition:raise ValueError('dispatch check failed')
def read_file(path,limit):
    with os.fdopen(os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb') as f:
        s=os.fstat(f.fileno())
        require(stat.S_ISREG(s.st_mode) and 0<s.st_size<=limit)
        data=f.read(limit+1)
        require(len(data)==s.st_size)
        return data
def pinned_version(path):
    # Fail closed: unreadable/odd manifest counts as not pinned.
    try:v=json.loads(read_file(path,65536)).get('version')
    except Exception:v=None
    return v==PIN,v
def validate_time(req):
    require(0<=time.time()-req['created']<600)
def bundle(base,code,slot):
    require(re.fullmatch('[a-f0-9]{12}-[a-f0-9]{12}',code) and type(slot) is int and 1<=slot<=4)
    prefix,checksum=code.split('-')
    paths=list((base/'forgemind_requests').glob(prefix+'*.json'))
    require(len(paths)==1)
    rid=paths[0].stem
    require(re.fullmatch('[0-9a-f]{32}',rid))
    r=json.loads(read_file(paths[0],2048))
    require(r['request_id']==rid and r['slot']==slot and r['toolpath_sha256'].startswith(checksum))
    validate_time(r)
    pid=r['plate_id']
    require(re.fullmatch('[a-f0-9]{32}',pid))
    folder=base/'forgemind_plates'/pid
    require(not folder.is_symlink())
    info=json.loads(read_file(folder/'ready.json',5000))
    require(info['dispatch_version']==1 and info['preview_sha256']==r['preview_sha256'])
    require(info['printer']=='Kobra 3 V2 0.4 mm' and info['material']=='Anycubic PLA')
    require(0<=time.time()-(folder/'ready.json').stat().st_mtime<=86400)
    data=read_file(folder/'review.gcode',220000000)
    require(hashlib.sha256(data).hexdigest()==r['toolpath_sha256']==info['toolpath_sha256'])
    require(b'; printer_settings_id = Anycubic Kobra 3 V2 0.4 nozzle' in data)
    require(re.findall(rb'^; filament_type = (.*)$',data,re.M)==[b'PLA'])
    require(info['settings_and_estimates']['print_sequence']=='by layer')
    mass=float(info['settings_and_estimates']['filament used [g]'])
    require(0<mass<1000)
    require(not (base/'forgemind_consumed'/pid).exists())
    return r,data,mass
def receipt(base,r,status,**extra):
    # Atomic: serialize first, write+fsync a temp file, then replace.
    body=json.dumps(dict(status=status,at=time.time(),request_id=r['request_id'],plate_id=r['plate_id'],**extra))
    dest=base/'forgemind_receipts'/(r['request_id']+'.json')
    tmp=dest.with_suffix('.tmp')
    with tmp.open('w') as f:
        f.write(body)
        f.flush()
        os.fsync(f.fileno())
    tmp.chmod(0o644)
    tmp.replace(dest)
def claim(base,r):
    validate_time(r)
    folder=base/'forgemind_consumed'
    folder.mkdir(exist_ok=True,mode=0o700)
    with (folder/r['plate_id']).open('x') as f:
        f.write(r['request_id'])
        f.flush()
        os.fsync(f.fileno())
    receipt(base,r,'submitting')
async def check(printer,slot,grams,cleared=None,now=None):
    await printer.update_info_from_api(with_project=True)
    require(printer.printer_online)
    idle=(printer.is_available and not printer.is_busy
          and not printer.latest_project_print_in_progress
          and not printer.latest_project_print_is_paused)
    # The only exception to normal idle: the exact admin-cleared zombie,
    # still inert (assess re-checks online/available/not busy/not paused
    # and every stale condition on these fresh attrs).
    require(idle or assess(printer,cleared,now)['kind']=='cleared')
    require(printer.connected_ace_units==1)
    ace=printer.primary_multi_color_box
    require(ace.box_id==0 and len(ace.slots)==4)
    spool=ace.slots[slot-1]
    require(spool.spool_present and spool.edit_status in (0,1) and spool.material_type.upper()=='PLA')
    mapping=printer.build_mapping_for_material_list(slot_index_list=[slot-1],
        material_list=[dict(paint_index=0,material_type='PLA',filament_used=grams)])
    require(len(mapping)==1 and mapping[0].spool_index==slot-1 and mapping[0].paint_index==0)
    return mapping
async def transmit(printer,r,data,grams,request_class,send_timeout=60,cleared=None):
    # Use the single-material mapping directly, preserving every reviewed byte.
    # Every check runs before the one send; the send is never retried here.
    api=printer._api_parent
    require(not getattr(api,'_lan_client',None))
    require(callable(api._send_order_start_print))
    mapping=await check(printer,r['slot'],grams,cleared=cleared)
    validate_time(r)
    file_id=await api.upload_file_to_cloud(file_name='ForgeMind_'+r['plate_id']+'.gcode',file_bytes=data,temp_file=True)
    require(type(file_id) is int and file_id>0)
    fresh=await check(printer,r['slot'],grams,cleared=cleared)
    require(fresh[0].as_box_mapping_data()==mapping[0].as_box_mapping_data())
    validate_time(r)
    request=request_class(file_id=file_id,is_delete_file=True)
    async with asyncio.timeout(send_timeout):
        msg=await api._send_order_start_print(printer=printer,print_request=request,ams_box_mapping=fresh)
    msgid=msg.strip() if isinstance(msg,str) and msg.strip() else None
    return dict(file_id=file_id,msgid=msgid,sent_at=time.time())
async def verify(printer,r,msgid,window=90,interval=10,poll_timeout=15,cleared=None):
    """Bounded post-send observation. Returns dict(status,polls,errors,state_only,project).
    accepted_verified: latest project is ours (name starts ForgeMind_<plate_id>).
    uncertain: a different project is printing/paused, every poll failed,
               or no msgid and our job never became visible.
    accepted: msgid present, polls worked, job not visible yet (bounded).
    v1.5.0: the exact cleared zombie, still inert, is not a foreign
    running job: keep polling for ours. If it resurrects it is foreign
    running -> uncertain."""
    name='ForgeMind_'+r['plate_id']
    deadline=time.monotonic()+window
    polls=errors=0
    state_only=False
    def out(status,project=None):
        return dict(status=status,polls=polls,errors=errors,state_only=state_only,project=project)
    while True:
        left=deadline-time.monotonic()
        if left<=0:break
        await asyncio.sleep(min(interval,left))
        left=deadline-time.monotonic()
        if left<=0:break
        polls+=1
        try:
            async with asyncio.timeout(min(poll_timeout,left)):
                await printer.update_info_from_api(with_project=True)
            p=printer.latest_project
            pname=getattr(p,'name',None) if p is not None else None
            pname=pname if isinstance(pname,str) and pname else None
            running=bool(printer.latest_project_print_in_progress or printer.latest_project_print_is_paused)
            busy=bool(running or printer.is_busy)
            inert_zombie=(cleared is not None
                          and assess(printer,cleared)['kind']=='cleared')
        except Exception:
            errors+=1
            continue
        if pname and pname.startswith(name):return out('accepted_verified',pname)
        if inert_zombie:continue  # cleared zombie still inert: not ours, not foreign
        if running and pname:return out('uncertain',pname)
        if busy:state_only=True
    if polls==0 or errors==polls:return out('uncertain')
    return out('accepted' if msgid else 'uncertain')
