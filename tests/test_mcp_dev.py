"""仅在独立 pytest 进程中使用临时配置。"""
import os
import tempfile
import time
from pathlib import Path
from uuid import uuid4
import pytest
from starlette.testclient import TestClient

from app.mcp import server as mcp_server, plan, batch
from app.mcp.access import issue, transaction, validate_scopes, SCOPES, TOOL_SCOPES
from app.mcp.keywords import default_word, make_word, Spec, Review

origin='https://testserver'

@pytest.fixture(scope='module', autouse=True)
def isolated(storage):
    with transaction() as db:
        db.insert("mcp_service", id=1, enabled=1, origin=origin)
    yield

def token(scopes):
    with transaction() as db:
        _,secret=issue(db,'临时测试',scopes,int(time.time())+300)
    return dict(origin=origin, credential='Bearer '+secret, key=secret[3:23], scopes=scopes)

def rpc(http,c,method='tools/list',params=None,**extra):
    headers={'authorization':c['credential'],'x-forwarded-proto':'https',
             'accept':'application/json, text/event-stream','mcp-protocol-version':'2025-11-25',**extra}
    return http.post('/mcp',headers=headers,json=dict(jsonrpc='2.0',id=1,method=method,params=params or {}))

@pytest.mark.parametrize('scopes',[['status:read'],['subscriptions:read'],['organize:preview'],list(SCOPES)])
def test_tools(scopes):
    c=token(scopes)
    with TestClient(mcp_server.application(),base_url=origin) as http:
        response=rpc(http,c)
        assert response.status_code==200,response.text
        assert {t['name'] for t in response.json()['result']['tools']}=={k for k,v in TOOL_SCOPES.items() if v in scopes}
        if 'organize:write' not in scopes:
            assert rpc(http,c,'tools/call',dict(name='organize_execute',arguments={'batch_id':'bad'})).json()['result']['isError']
        assert rpc(http,c,origin='https://other').status_code==403
        with transaction() as db:
            db.update('mcp_token', {'_id': c['key']}, {'revoked': 1})
        assert rpc(http,c).status_code==401

@pytest.mark.parametrize('permission',['subscriptions:add','organize:write','organize:attachments','unknown'])
def test_permissions(permission):
    with pytest.raises(ValueError): validate_scopes([permission])

@pytest.mark.parametrize('movie',[True,False])
def test_keywords(movie):
    names=[dict(title=x,iso_639_1='en') for x in ['Zebra','Alpha']]
    info={'title' if movie else 'name':'天际线','alternative_titles':{'titles' if movie else 'results':names},'translations':{'translations':[]}}
    assert default_word(info,movie)['keyword']=='Zebra'
    names.clear()
    assert default_word(info,movie)['keyword']=='天际线'
    assert make_word(Spec(mode='manual',value='[组]  A'),info,movie,None,None,None)['keyword']=='[组]  A'
    hint=dict(team='ANi',team_verified=True,season=None,episode=False,title='天际线')
    assert make_word(Spec(mode='filename',title_part='天际线',subtitle_language='简中'),info,movie,None,'[ANi] 天际线 [简中].mkv',hint)['keyword']=='ANi 天际线 简中'

@pytest.mark.parametrize('mode',['MOVE','COPY','SOFTLINK','LINK'])
def test_transfer(mode,tmp_path):
    a,b=tmp_path/'source',tmp_path/'target'
    a.write_bytes(b'new')
    b.write_bytes(b'old')
    with pytest.raises((OSError,Review)): batch.operate(a,b,mode,3)
    assert a.read_bytes()==b'new' and b.read_bytes()==b'old'
    b.unlink()
    batch.operate(a,b,mode,3)
    assert b.read_bytes()==b'new' and a.exists()==(mode!='MOVE')

from types import SimpleNamespace
from app.mcp import subscriptions as subs

def test_subscriptions(monkeypatch):
    with transaction() as db:
        db.insert("rss_tvs", name="剧集", year="2020", season="S01", tmdbid="123", keyword="原词",
                  **dict.fromkeys("image search_sites over_edition filter_order filter_restype filter_pix filter_rule filter_team save_path download_setting fuzzy_match total_ep current_ep total lack state desc note".split()))
        db.insert("rss_tvs", name="剧集", year="2020", season="S02", tmdbid="456",
                  **dict.fromkeys("keyword image search_sites over_edition filter_order filter_restype filter_pix filter_rule filter_team save_path download_setting fuzzy_match total_ep current_ep total lack state desc note".split()))
        db.insert("rss_movies", name="电影", year="2020", tmdbid="123",
                  **dict.fromkeys("keyword image search_sites over_edition filter_order filter_restype filter_pix filter_rule filter_team save_path download_setting fuzzy_match state desc note".split()))
    info={'seasons':[dict(season_number=i,episode_count=5) for i in range(4)]}
    monkeypatch.setattr(subs,'_detail',lambda item:info)
    monkeypatch.setattr(subs,'_available_sites',lambda:['测试站'])
    item=dict(type='TV',title='剧集',year='2020',tmdb_id=123)
    candidate=subs._store('alice','candidate',(item,None,None,None))
    def preview(owner,seasons):
        return subs.preview(owner,candidate,seasons,Spec(mode='manual',value='新词'),None,None,'include',['测试站'])
    for owner,seasons in [('alice',None),('alice',[1,1]),('bob',[3])]:
        with pytest.raises(Review): preview(owner,seasons)
    rows=preview('alice',[0,1,2,3,4])['items']
    assert [r['status'] for r in rows]==['ready','exists','conflict','ready','invalid']
    assert rows[1]['existing_keyword']=='原词'
    with transaction() as db:
        assert subs._existing(db,dict(item,type='MOV',title='电影'),None)['status']=='exists'

@pytest.fixture
def collection(tmp_path,monkeypatch):
    import app.filetransfer as ft
    root=tmp_path/'source'
    root.mkdir()
    dest=tmp_path/'lib'
    dest.mkdir()
    c=token(list(SCOPES))
    plan.grant_paths(c['key'],[str(root)],True)
    rid=plan.roots(c['key'])[0]['id']
    fake=SimpleNamespace(_ignored_paths='',_ignored_files='',_min_filesize=0,
        dbhelper=SimpleNamespace(insert_transfer_history=lambda *args:None))
    monkeypatch.setattr(ft,'FileTransfer',lambda:fake)
    def verify(source,relative,item,rule,execution=False):
        ev=dict(target=str(dest/(item.title+'.mkv')),input=item.model_dump(),rule=None,mode='MOVE',library=str(dest))
        return (ev,fake,None) if execution else ev
    for mod in (plan,batch): monkeypatch.setattr(mod,'verify',verify)
    def scan():
        pid=plan.begin(c,rid,'')['plan_id']
        plan._scanner.submit(lambda:None).result(timeout=10)
        assert plan.page(c,pid,0,50)['state']=='scanned'
        return pid
    return root,dest,c,rid,scan

def seed(root,n):
    for i in range(n):
        f=root/f'片名{i}.mkv'
        f.write_bytes(b'original')
        os.utime(f,(1,1))

def review_all(c,pid,same=False):
    offset=0
    while True:
        p=plan.page(c,pid,offset,5)
        items=[plan.Candidate(file_id=f['file_id'],title='一样' if same else Path(f['name']).stem,kind='MOVIE',year=2020) for f in p['items']]
        if items: plan.review(c,pid,items,None)
        offset=p['next_cursor']
        if offset is None: return plan.page(c,pid,0,50)

def test_scan(collection):
    root,dest,c,rid,scan=collection
    (root/'extra.txt').write_text('keep')
    (root/'link').symlink_to(dest)
    for folder in ('..',str(dest),'link'):
        with pytest.raises(Review): plan.begin(c,rid,folder)
    pid=scan()
    p=plan.page(c,pid,0,50)
    assert not p['items'] and p['other']==1 and p['skipped']==1
    with pytest.raises(Review): plan.page(token(list(SCOPES)),pid,0,50)
    seed(root,6)
    assert not plan.page(c,pid,0,50)['items']
    assert review_all(c,scan(),True)['counts']=={'conflict':6}

def wait(c,bid):
    for _ in range(200):
        r=batch.execute(c,bid,False)
        if r['state'] not in ('running','pausing'): return r
        time.sleep(.02)
    pytest.fail('批次超时')

def test_batches(collection):
    root,dest,c,rid,scan=collection
    seed(root,12)
    txt=root/'片名0.txt'
    txt.write_text('keep')
    pid=scan()
    with pytest.raises(Review): batch.propose(c,pid,0,None,'unreviewed')
    p=review_all(c,pid)
    assert p['counts']=={'ready':12}
    r=batch.propose(c,pid,p['version'],None,'trial')
    bid=r['id']
    assert len(r['items'])==10
    assert batch.execute(c,bid,False)['state']=='approved'
    assert not list(dest.iterdir())
    batch.execute(c,bid,True)
    assert wait(c,bid)['state']=='done'
    assert batch.propose(c,pid,p['version'],None,'trial')['id']==bid
    assert len(list(dest.iterdir()))==10 and txt.read_text()=='keep'
    assert len(batch.propose(c,pid,p['version'],None,'next')['items'])==2

@pytest.mark.parametrize('change',['source','target','token','root'])
def test_changed(collection,change):
    root,dest,c,rid,scan=collection
    seed(root,1)
    pid=scan()
    p=review_all(c,pid)
    bid=batch.propose(c,pid,p['version'],None,'trial')['id']
    if change=='source': (root/'片名0.mkv').write_bytes(b'changed')
    if change=='target': (dest/'片名0.mkv').write_bytes(b'old')
    if change=='token':
        with transaction() as db: db.update('mcp_token', {'_id': c['key']}, {'scopes': 'organize:preview'})
    if change=='root':
        with plan.store(True) as db: db.delete('mcp_roots', {'id': rid})
        with pytest.raises(Review): batch.execute(c,bid,True)
    else:
        batch.execute(c,bid,True)
        assert wait(c,bid)['state']=='stopped'
    assert (root/'片名0.mkv').exists()
    if change=='target': assert (dest/'片名0.mkv').read_bytes()==b'old'

def test_pause_resume(collection,monkeypatch):
    root,dest,c,_,scan=collection
    seed(root,2)
    pid=scan()
    p=review_all(c,pid)
    bid=batch.propose(c,pid,p['version'],None,'pause')['id']
    verify=batch.verify
    def pause(*a,**kw):
        batch.decide(bid,'pause_batch')
        return verify(*a,**kw)
    monkeypatch.setattr(batch,'verify',pause)
    batch.execute(c,bid,True)
    r=wait(c,bid)
    assert r['state']=='paused' and all(i['state']=='queued' for i in r['items'])
    assert not list(dest.iterdir())
    monkeypatch.setattr(batch,'verify',verify)
    batch.decide(bid,'approve_batch')
    batch.execute(c,bid,True)
    assert wait(c,bid)['state']=='done'

@pytest.mark.parametrize('case',['before','after','both','missing'])
def test_interrupted(collection,case):
    root,dest,c,_,scan=collection
    seed(root,1)
    pid=scan()
    p=review_all(c,pid)
    bid=batch.propose(c,pid,p['version'],None,'interrupt')['id']
    with plan.store(True) as db:
        db.change("mcp_batches", {"id": bid}, {"state": "running"})
        db.change("mcp_actions", {"batch": bid}, {"state": "applying"})
    source=root/'片名0.mkv'
    target=dest/source.name
    if case=='after': source.rename(target)
    if case=='both': target.write_bytes(b'other')
    if case=='missing': source.rename(root/'moved')
    plan.recover()
    r=batch.execute(c,bid,False)
    assert r['state']=={'before':'paused','after':'done','both':'stopped','missing':'stopped'}[case]
    assert r['items'][0]['state']=={'before':'queued','after':'done','both':'uncertain','missing':'uncertain'}[case]

def test_attachment(collection):
    root,dest,c,_,scan=collection
    seed(root,1)
    sub=root/'片名0.zh.srt'
    sub.write_bytes(b'keep')
    pid=scan()
    p=review_all(c,pid)
    fid=p['items'][0]['file_id']
    def run(nonce,attachment=None):
        bid=batch.propose(c,pid,p['version'],[fid],nonce,attachment)['id']
        batch.execute(c,bid,True)
        r=wait(c,bid)
        assert r['state']=='done'
        return Path(r['items'][0]['target'])
    run('main')
    assert batch.sidecars(c,pid,fid)['names']==[sub.name]
    with pytest.raises(Review): run('bad',batch.Attachment(name=sub.name,action='move',destination='../outside.srt'))
    q=run('isolate',batch.Attachment(name=sub.name,action='quarantine'))
    assert not sub.exists() and q.read_bytes()==b'keep'
    assert run('restore',batch.Attachment(name=q.name,action='restore'))==sub
    assert sub.read_bytes()==b'keep' and not q.exists()

@pytest.mark.parametrize('name,kind,season,episodes,ok',[
    ('剧名.S02E03-E05.mkv','TV',2,[3,4,5],True),
    ('剧名.S02E03-E05.mkv','TV',2,[3],False),
    ('剧名.S02E03.mkv','MOVIE',None,[],False),
    ('剧名.S00E01.mkv','TV',0,[1],True),
    ('剧名.S02E03.mkv','ANIME',1,[3],False)])
def test_extract(name,kind,season,episodes,ok):
    it=plan.Candidate(file_id='1',title='剧名',year=2020,kind=kind,season=season,episodes=episodes)
    if ok: assert plan.extract(Path(name),it,None)==('剧名',season,episodes)
    else:
        with pytest.raises(Review): plan.extract(Path(name),it,None)

@pytest.mark.parametrize('kind',['MOV','TV'])
def test_add(monkeypatch,kind):
    from app.helper import DbHelper
    from app.utils.types import MediaType
    c=token(list(SCOPES))
    sid=888 if kind=='MOV' else 999
    info=dict(id=sid,title='样本',name='样本',release_date='2021-01-01',first_air_date='2021-01-01',
              media_type=MediaType.MOVIE if kind=='MOV' else MediaType.TV,
              seasons=[dict(season_number=i,episode_count=5) for i in (1,2)])
    monkeypatch.setattr(subs,'_detail',lambda item:info)
    monkeypatch.setattr(subs,'_available_sites',lambda:['测试站'])
    service=object.__new__(subs.Subscribe)
    service.media=subs.Media
    service.dbhelper=DbHelper()
    monkeypatch.setattr(subs,'Subscribe',lambda:service)
    monkeypatch.setattr(subs.MetaBase,'get_message_image',lambda self:'')
    monkeypatch.setattr(subs.MetaBase,'get_poster_image',lambda self,*a,**kw:'')
    item=dict(type=kind,title='样本',year='2021',tmdb_id=sid)
    candidate=subs._store(c['key'],'candidate',(item,None,None,None))
    seasons=[1,2] if kind=='TV' else None
    def preview():
        return subs.preview(c['key'],candidate,seasons,Spec(mode='manual',value='[ANi] 样本'),None,None,'include',['测试站'])
    pid=preview()['preview_id']
    def submit():
        return subs.add(c['key'],pid,'request',['测试站'],origin,c['credential'])
    result=submit()
    assert result['added']==(2 if seasons else 1)
    assert submit()['replayed']
    assert all(i['status']=='exists' and i['existing_keyword']=='[ANi] 样本' for i in preview()['items'])

@pytest.mark.parametrize('gib,count',[(26,1),(25,2),(51,1)])
def test_size(collection,gib,count):
    root,dest,c,rid,scan=collection
    seed(root,3)
    for file in root.iterdir():
        with file.open('r+b') as out: out.truncate(gib*1024**3)
        os.utime(file,(1,1))
    pid=scan()
    p=review_all(c,pid)
    r=batch.propose(c,pid,p['version'],None,'trial')
    assert len(r['items'])==count
    batch.decide(r['id'],'cancel_batch')
    assert batch.execute(c,r['id'],True)['state']=='cancelled'
    assert len(list(root.iterdir()))==3 and not list(dest.iterdir())

def test_many(collection):
    root,dest,c,rid,scan=collection
    seed(root,135)
    pid=scan()
    p=review_all(c,pid)
    assert p['counts']=={'ready':135}
    r=batch.propose(c,pid,p['version'],None,'trial')
    batch.execute(c,r['id'],True)
    assert wait(c,r['id'])['state']=='done'
    r2=batch.propose(c,pid,p['version'],None,'next')
    assert len(r2['items'])==100
    assert not {x['file'] for x in r['items']} & {x['file'] for x in r2['items']}
    assert len(list(root.iterdir()))==125

@pytest.mark.parametrize('suffix',['','/'])
def test_management(suffix):
    from fastapi import FastAPI
    from app.mcp.admin import routes
    import jwt
    app = FastAPI()
    app.state.secret_key = os.urandom(32)
    app.include_router(routes, prefix='/api/v1/mcp-admin')
    path='/api/v1/mcp-admin'+suffix
    with TestClient(app, base_url='http://localhost') as client:
        assert client.get(path).status_code == 401
        client.cookies.set("session", jwt.encode(dict(uid=0, remember=False, exp=int(time.time())+300), app.state.secret_key))
        response=client.get(path)
        assert response.status_code==200
        headers={'Origin':'http://localhost'}
        assert client.post(path,json={'action':'refresh'},headers=headers).status_code==403
        headers['X-MCP-CSRF']=response.json()['csrf']
        assert client.post(path,json={'action':'refresh'},headers=headers).status_code==200

        def post(action, **data):
            return client.post(path,json=dict(action=action,**data),headers=headers)
        secret=post('create', name='编辑测试', scopes=['status:read'], days=1).json()['secret']
        key=secret[3:23]
        from app.mcp.access import authorize
        def current():
            return authorize(origin,'Bearer '+secret)
        with transaction() as db:
            old=db.get('mcp_token',key).expires
        assert post('update',id=key,scopes=['subscriptions:add']).status_code==400
        assert post('update',id=key,days=366).status_code==400
        assert post('update',id=key,scopes=['organize:preview']).status_code==400
        assert current()[2]==['status:read']
        with tempfile.TemporaryDirectory() as folder:
            assert post('update',id=key,scopes=['organize:preview'],paths=[folder]).status_code==200
            with transaction() as db:
                assert db.get('mcp_token',key).expires==old
            assert post('update',id=key,scopes=list(SCOPES),days=0).status_code==200
            assert set(current()[2])==set(SCOPES)
            with transaction() as db:
                t=db.get('mcp_token',key)
                assert t.expires==0
                db.update('mcp_token', {'_id': key}, {'expires': 1})
            assert current()[0]==401
            assert post('update',id=key,scopes=['status:read']).status_code==400
            assert post('update',id=key,scopes=['status:read'],days=7).status_code==200
            assert current()==(200,key,['status:read'])
            assert post('revoke',id=key).status_code==200
            assert post('update',id=key,days=0).status_code==400
            assert current()[0]==401
