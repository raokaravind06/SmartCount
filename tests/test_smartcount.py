from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import hashlib
import unittest
import os
from dataclasses import replace
from unittest.mock import patch
from urllib.parse import urlparse,parse_qs
from fastapi.testclient import TestClient
from config import Config
from engine import Event
from integration import GatewayError, normalize, Gateway, is_fully_matched
from main import create_app
from queue_state import Queue
import httpx

CFG=Config('https://smartcount.test','https://infor.test/authorize','https://infor.test/token',
           'example-client','test-secret','https://infor.test/identity','DEM','SmartCount-Operator',
           'wmwhse5','https://infor.test/tenant/WM/wmwebservice_rest','https://infor.test/result',read_only=False,matched_only=False)
def rows(*items):
    return [dict(taskdetailkey=f'T{i}',tasktype='CC',status='0',whseid='wmwhse5',fromloc=loc,fromid=lpn,
                 sku='SK001',storerkey='TEST',lot='LOT1',uom='6',packkey='1-20',qty=10)
            for i,(loc,lpn) in enumerate(items,1)]

class FakeGateway:
    def __init__(self,source):
        self.source=source
        self.submissions=[]
        self.fail=False
        self.denied=False
        self.pull_denied=False
        self.pull_calls=0
        self.accepted=set()
    def token(self,code,verifier):
        assert verifier
        return {'access_token':'delegated-'+code,'token_type':'Bearer','expires_in':3600}
    def user(self,token):
        if self.denied:raise GatewayError('Role required',403)
        suffix=token.removeprefix('delegated-')
        return suffix,suffix
    def pull(self,token):
        self.pull_calls+=1
        if self.pull_denied: raise GatewayError('WMS access denied',403)
        return normalize(self.source,CFG.warehouse)
    def submit(self,token,body):
        self.submissions.append((token,body))
        if self.fail:raise GatewayError('Timeout awaiting WMS')
        self.accepted.add(body['event_id'])
        return {'event_id':body['event_id'],'accepted':True}
    def revoke(self,token):pass

USERS=[('u'+str(i),'operator'+str(i),'token'+str(i)) for i in range(1,5)]

class QueueTests(unittest.TestCase):
    def setUp(self):
        self.g=FakeGateway(rows(('AR001','L1'),('AR001','L2'),('AR002','L3'),('AR003','L4')))
        self.q=Queue(self.g,CFG.warehouse)
        self.u=USERS[0]
        self.q.pull(self.u)
    def evt(self,action,st=None,value='',user=None):
        st=st or {}
        return self.q.event(Event(action=action,value=value,location=st.get('location'),revision=st.get('revision',0)),user or self.u)
    def claim(self,user=None,direction='forward'):
        return self.evt('next',value=direction,user=user)
    def scan(self,st,value,user=None):return self.evt('scan',st,value,user)
    def count(self,st,lpns,user=None):
        for l in lpns:st=self.scan(st,l,user)
        return self.evt('finish',st,user=user)
    def test_exact_first_pass_and_summary(self):
        x=self.claim()
        self.assertEqual(x['location'],'AR001')
        x=self.scan(x,'AR001')
        x=self.count(x,['L2','L1'])
        self.assertTrue(x['completed'])
        self.assertEqual(x['completion']['attempts'],1)
        self.assertEqual(x['completion']['caseCount'],2)
        self.assertEqual(self.g.submissions[0][0],self.u[2])
        body=self.g.submissions[0][1]
        self.assertEqual(body['counted'],['L1','L2'])
        self.assertNotIn('quantities',body)
        self.assertEqual(body['operator']['subject'],self.u[0])
    def test_missing_and_recovered_lostcase(self):
        x=self.scan(self.claim(),'AR001')
        x=self.count(x,['L1'])
        self.assertEqual(x['attempt'],2)
        x=self.count(x,['L1'])
        self.assertEqual(x['completion']['moves'][0]['target'],'LOSTCASE')
        y=self.scan(self.claim(),'AR002')
        y=self.count(y,['L3','L2'])
        self.assertEqual(y['attempt'],2)
        y=self.count(y,['L3','L2'])
        self.assertEqual(y['completion']['moves'][0]['kind'],'FOUND_FROM_LOSTCASE')
    def test_fourth_final_mismatch_and_unknown(self):
        x=self.scan(self.claim(),'AR001')
        for i,seq in enumerate((['L1'],['L2'],[],['L1','UNKNOWN']),1):
            x=self.count(x,seq)
            if i<4:self.assertEqual(x['attempt'],i+1)
        self.assertTrue(x['completed'])
        self.assertEqual(x['completion']['attempts'],4)
        self.assertTrue(any(m['source']=='UNKNOWN' for m in x['completion']['moves']))
    def test_consecutive_second_third(self):
        x=self.scan(self.claim(),'AR001')
        x=self.count(x,['L1'])
        x=self.count(x,['L2'])
        x=self.count(x,['L2'])
        self.assertEqual(x['completion']['attempts'],3)
    def test_same_cardinality_wrong_lpn_recount(self):
        x=self.scan(self.claim(),'AR001')
        x=self.count(x,['L1','L3'])
        self.assertEqual(x['attempt'],2)
        x=self.count(x,['L1','L3'])
        self.assertEqual(x['completion']['attempts'],2)
        self.assertEqual({m['kind'] for m in x['completion']['moves']},{'MISSING','FOUND_EXTRA'})
    def test_three_simultaneous_operators_release_stale(self):
        barrier=Barrier(3)
        def claim(u):
            barrier.wait()
            return self.claim(u)
        with ThreadPoolExecutor(max_workers=3) as pool:
            states=list(pool.map(claim,USERS[:3]))
        self.assertEqual({x['location'] for x in states},{'AR001','AR002','AR003'})
        a,b=states[:2]
        for action in ('scan','release','finish'):
            with self.assertRaises(Exception):self.evt(action,a,a['location'],USERS[1])
        a2=self.scan(a,a['location'],USERS[0])
        with self.assertRaises(Exception):self.evt('release',a,user=USERS[0])
        self.evt('release',a2,user=USERS[0])
        c=self.claim(USERS[3])
        self.assertEqual(c['location'],a['location'])
        with self.assertRaises(Exception):self.evt('release',a2,user=USERS[0])
    def test_resume_preserves_scans(self):
        a=self.scan(self.claim(),'AR001')
        a=self.scan(a,'L1')
        b=self.claim(direction='reverse')
        self.assertEqual(b['location'],'AR001')
        self.assertEqual(b['scans'],['L1'])
        self.assertFalse(b['confirmed'])
    def test_duplicate_scan_and_wrong_location(self):
        x=self.claim()
        with self.assertRaises(Exception):self.scan(x,'AR002')
        x=self.scan(x,'AR001')
        x=self.scan(x,'L1')
        with self.assertRaises(Exception):self.scan(x,'L1')
    def test_multiple_pulls_dedup_and_no_overwrite(self):
        a=self.claim()
        self.g.source=rows(('AR001','L1'),('AR001','L2'),('AR002','L3'),('AR003','L4'),('AR004','L5'))
        b=self.q.pull(USERS[1])
        self.assertIn('Added 1',b['message'])
        self.assertEqual(len(self.q.tasks),5)
        a=self.scan(a,'AR001')
        self.assertTrue(a['confirmed'])
        b=self.q.pull(USERS[1])
        self.assertIn('Added 0',b['message'])
    def test_failed_submission_stable_retry(self):
        self.g.fail=True
        x=self.scan(self.claim(),'AR001')
        x=self.count(x,['L1','L2'])
        self.assertTrue(x['pending'])
        self.assertFalse(x['completed'])
        with self.assertRaises(Exception):self.evt('release',x)
        with self.assertRaises(Exception):self.evt('finish',x)
        # Another operator can count an unrelated location while pending.
        b=self.scan(self.claim(USERS[1]),'AR002',USERS[1])
        b=self.scan(b,'L3',USERS[1])
        self.g.fail=False
        x=self.evt('retry',x)
        self.assertTrue(x['completed'])
        self.assertEqual(self.g.submissions[0][1],self.g.submissions[1][1])
        self.assertEqual(self.q.state(USERS[1])['scans'],['L3'])
    def test_lease_expiry_releases_unfinished(self):
        x=self.claim()
        self.q.s['jobs'][x['location']]['touched']-=1900
        y=self.claim(USERS[1])
        self.assertEqual(y['location'],x['location'])
        with self.assertRaises(Exception):self.evt('release',x)
    def test_unavailable_legacy_admin_actions(self):
        with self.assertRaises(Exception):self.evt('force_release')
    def test_blank_lpn_locations_excluded_from_queue(self):
        source=rows(('AR001',''),('AR002','   '),('AR003',None),('AR004','L4'),('AR005',''))
        source[-1].pop('fromid')
        g=FakeGateway(source)
        q=Queue(g,CFG.warehouse)
        q.pull(self.u)
        self.assertEqual(q.inventory,{'AR004':['L4']})
        self.assertEqual(set(q.tasks),{'T4'})
        a=q.event(Event(action='next'),self.u)
        self.assertEqual(a['location'],'AR004')

    def test_all_blank_lpn_tasks_no_work(self):
        q=Queue(FakeGateway(rows(('AR001',' '),('AR002',None))),CFG.warehouse)
        a=q.pull(self.u)
        self.assertTrue(a['routeDone'])
        self.assertEqual(q.inventory,{})
        self.assertEqual(q.tasks,{})


class MatchedOnlyTests(unittest.TestCase):
    def setUp(self):
        self.g=FakeGateway(rows(('AR001','L1'),('AR001','L2'),('AR002','L3')))
        self.q=Queue(self.g,CFG.warehouse,matched_only=True)
        self.user=USERS[0]
        self.q.pull(self.user)

    def evt(self,action,st=None,value=''):
        st=st or {}
        return self.q.event(Event(action=action,value=value,location=st.get('location'),revision=st.get('revision',0)),self.user)
    def claim(self,loc):
        a=self.evt('next')
        self.assertEqual(a['location'],loc)
        return self.evt('scan',a,loc)
    def count(self,a,scans):
        for barcode in scans:a=self.evt('scan',a,barcode)
        return self.evt('finish',a)

    def test_exact_match_posts_all_tasks_and_acknowledges(self):
        a=self.count(self.claim('AR001'),['L1','L2'])
        self.assertTrue(a['completed'])
        self.assertTrue(a['completion']['posted'])
        self.assertEqual(len(self.g.submissions),1)
        body=self.g.submissions[0][1]
        self.assertTrue(is_fully_matched(body,CFG.warehouse))
        self.assertEqual(len(body['tasks']),2)
        self.assertEqual(body['moves'],[])

    def test_missing_defers_entire_location_and_does_not_move_lostcase(self):
        a=self.count(self.claim('AR001'),['L1'])
        a=self.count(a,['L1'])
        self.assertTrue(a['completion']['deferred'])
        self.assertFalse(a['completion']['posted'])
        self.assertEqual(self.g.submissions,[])
        self.assertEqual(self.q.pending,{})
        self.assertEqual(self.q.s.get('lost_locks',{}),{})
        self.assertEqual(self.q.s.get('positions',{}),{})
        self.assertEqual(a['deferredCount'],1)
        self.assertNotIn('AR001',self.q.s['jobs'])
        b=self.count(self.claim('AR002'),['L3'])
        self.assertTrue(b['completion']['posted'])
        self.assertEqual(len(self.g.submissions),1)
        self.assertEqual(self.g.submissions[0][1]['location'],'AR002')
        self.q.pull(self.user)
        self.assertEqual(self.evt('next')['location'],'AR001')

    def test_known_extra_does_not_block_actual_location(self):
        a=self.count(self.claim('AR001'),['L1','L2','L3'])
        a=self.count(a,['L1','L2','L3'])
        self.assertTrue(a['completion']['deferred'])
        self.assertEqual(self.g.submissions,[])
        self.assertEqual(self.q.s.get('positions',{}),{})
        b=self.count(self.claim('AR002'),['L3'])
        self.assertTrue(b['completion']['posted'])
        self.assertEqual(len(self.g.submissions),1)

    def test_unknown_lpn_and_fourth_count_variance_never_sent(self):
        a=self.claim('AR001')
        for scans in (['L1'],['L2'],['L1','UNKNOWN'],['UNKNOWN']):
            a=self.count(a,scans)
        self.assertEqual(a['completion']['attempts'],4)
        self.assertTrue(a['completion']['deferred'])
        self.assertEqual(self.g.submissions,[])

    def test_final_exact_after_recount_can_post(self):
        a=self.count(self.claim('AR001'),['L1'])
        a=self.count(a,['L1','L2'])
        self.assertEqual(a['attempt'],3)
        a=self.count(a,['L2','L1'])
        self.assertTrue(a['completion']['posted'])
        self.assertEqual(len(self.g.submissions),1)

class AuthTests(unittest.TestCase):
    def setUp(self):
        self.g=FakeGateway(rows(('AR001','L1')))
        self.app=create_app(CFG,self.g)
        self.c=TestClient(self.app,base_url=CFG.public_origin,follow_redirects=False)
        self.headers={'X-SmartCount-Request':'1','Origin':CFG.public_origin}
    def state_code(self):
        r=self.c.get('/auth/start')
        self.assertEqual(r.status_code,303)
        p=parse_qs(urlparse(r.headers['location']).query)
        self.assertEqual(p['code_challenge_method'],['S256'])
        self.assertIn('HttpOnly',r.headers['set-cookie'])
        return p['state'][0]
    def login(self):
        st=self.state_code()
        r=self.c.get('/auth/callback',params={'code':'infor-user','state':st})
        self.assertEqual(r.status_code,303,r.text)
        return st
    def test_infor_identity_and_protected_workflow(self):
        self.assertEqual(self.c.get('/state').status_code,401)
        self.assertEqual(self.c.get('/').headers['location'],'/auth/start')
        self.login()
        self.assertEqual(self.c.get('/state').json()['username'],'infor-user')
        self.assertIsNone(self.c.get('/state').json()['warehouse'])
        self.assertEqual(self.c.post('/pull',headers=self.headers,json={'warehouse':self.c.get('/state').json().get('warehouse') or 'wmwhse5'}).status_code,409)
        self.assertEqual(self.c.post('/warehouse',headers=self.headers,json={'warehouse':'wmwhse5'}).status_code,200)
        self.assertEqual(self.c.post('/pull',json={'warehouse':'wmwhse5'}).status_code,403)
        self.assertEqual(self.c.post('/pull',headers=self.headers,json={'warehouse':self.c.get('/state').json().get('warehouse') or 'wmwhse5'}).status_code,200)
        self.assertEqual(self.c.post('/event',headers=self.headers,json={'action':'next','warehouse':'wmwhse5'}).json()['location'],'AR001')
        self.assertEqual(self.c.post('/logout',headers=self.headers).status_code,200)
        self.assertEqual(self.c.get('/state').status_code,401)
    def test_forged_identity_rejected(self):
        r=self.c.get('/state?username=admin',headers={'X-MS-CLIENT-PRINCIPAL':'fake','X-User':'admin'})
        self.assertEqual(r.status_code,401)
    def test_state_binding_replay_and_role_denial(self):
        st=self.state_code()
        self.assertEqual(self.c.get('/auth/callback',params={'code':'u','state':'fake'}).status_code,400)
        self.assertEqual(self.c.get('/auth/callback',params={'code':'u','state':st}).status_code,400)
        st=self.state_code();self.g.denied=True
        self.assertEqual(self.c.get('/auth/callback',params={'code':'u','state':st}).status_code,403)
        self.assertEqual(self.c.get('/state').status_code,401)
    def test_cross_origin_and_no_admin_routes(self):
        self.login()
        self.assertEqual(self.c.post('/pull',headers={'X-SmartCount-Request':'1','Origin':'https://other.test'}).status_code,403)
        self.assertEqual(self.c.get('/users').status_code,404)
        self.assertEqual(self.c.get('/integration').status_code,404)
    def test_no_credentials_in_ui(self):
        self.login()
        r=self.c.get('/')
        self.assertEqual(r.status_code,200)
        self.assertNotIn('test-secret',r.text)
        self.assertNotIn('delegated-infor-user',r.text)

    def test_roleless_warehouse_selection_requires_wms_read_access(self):
        self.app=create_app(replace(CFG,role='',allow_all_authenticated=True),self.g)
        self.c=TestClient(self.app,base_url=CFG.public_origin,follow_redirects=False)
        self.login()
        self.g.pull_denied=True
        r=self.c.post('/warehouse',headers=self.headers,json={'warehouse':'wmwhse5'})
        self.assertEqual(r.status_code,403)
        self.assertIsNone(self.c.get('/state').json()['warehouse'])
        self.assertEqual(self.c.post('/event',headers=self.headers,json={'action':'next','warehouse':'wmwhse5'}).status_code,409)
        self.g.pull_denied=False
        self.assertEqual(self.c.post('/warehouse',headers=self.headers,json={'warehouse':'wmwhse5'}).status_code,200)
        self.assertEqual(self.g.pull_calls,2)
        self.assertFalse(self.c.get('/state').json()['pulled'])
        self.assertEqual(self.g.submissions,[])
        self.assertEqual(self.c.post('/pull',headers=self.headers,json={'warehouse':self.c.get('/state').json().get('warehouse') or 'wmwhse5'}).status_code,200)
        self.assertTrue(self.c.get('/state').json()['pulled'])
        self.assertEqual(self.g.pull_calls,3)

    def test_multiwarehouse_read_only_and_isolation(self):
        alt=FakeGateway(rows(('AR001','L2')))
        self.g.for_warehouse=lambda warehouse: alt
        cfg=replace(CFG,read_only=True,submit_url='',warehouses=('wmwhse5','wmwhse6'))
        self.app=create_app(cfg,self.g)
        self.c=TestClient(self.app,base_url=CFG.public_origin,follow_redirects=False)
        self.login()
        self.assertEqual(self.c.get('/state').json()['warehouses'],['wmwhse5','wmwhse6'])
        def select(w):
            return self.c.post('/warehouse',headers=self.headers,json={'warehouse':w})
        def evt(action,st=None,value=''):
            st=st or {}
            return self.c.post('/event',headers=self.headers,json={'action':action,'value':value,'warehouse':self.c.get('/state').json()['warehouse'],
                'location':st.get('location'),'revision':st.get('revision',0)})
        self.assertEqual(select('unauthorized').status_code,400)
        self.assertEqual(select('wmwhse5').status_code,200)
        self.assertEqual(self.c.post('/pull',headers=self.headers,json={'warehouse':self.c.get('/state').json().get('warehouse') or 'wmwhse5'}).status_code,200)
        a=evt('next').json()
        self.assertEqual(a['warehouse'],'wmwhse5')
        self.assertEqual(a['location'],'AR001')
        self.assertEqual(select('wmwhse6').status_code,409)
        a=evt('scan',a,'AR001').json()
        a=evt('scan',a,'L1').json()
        a=evt('finish',a).json()
        self.assertTrue(a['readOnly'])
        self.assertTrue(a['completed'])
        self.assertIn('NOT posted',a['message'])
        self.assertEqual(self.g.submissions,[])
        self.assertEqual(select('wmwhse6').status_code,200)
        self.assertEqual(self.c.post('/event',headers=self.headers,json={'action':'next','warehouse':'wmwhse5'}).status_code,409)
        self.assertEqual(self.c.post('/pull',headers=self.headers,json={'warehouse':'wmwhse5'}).status_code,409)
        self.assertFalse(self.c.get('/state').json()['pulled'])
        self.assertEqual(self.c.post('/pull',headers=self.headers,json={'warehouse':self.c.get('/state').json().get('warehouse') or 'wmwhse5'}).status_code,200)
        b=evt('next').json()
        self.assertEqual(b['warehouse'],'wmwhse6')
        self.assertEqual(b['location'],'AR001')
        b=evt('scan',b,'AR001').json()
        b=evt('scan',b,'L2').json()
        b=evt('finish',b).json()
        self.assertTrue(b['completed'])
        self.assertEqual(alt.submissions,[])
        self.assertEqual(select('wmwhse5').status_code,200)
        self.assertTrue(self.c.get('/state').json()['routeDone'])
        # Read-only test can be repeated; WMS itself has not completed tasks.
        self.assertEqual(self.c.post('/pull',headers=self.headers,json={'warehouse':self.c.get('/state').json().get('warehouse') or 'wmwhse5'}).status_code,200)
        self.assertEqual(evt('next').json()['location'],'AR001')


    def test_five_test_operators_require_oauth_and_one_active_at_a_time(self):
        cfg=replace(CFG,operator_selection=True,read_only=True,identity_url='',role='',submit_url='')
        self.g.denied=True  # verified-identity API is not invoked in this mode
        self.g.source=rows(('AR001','L1'),('AR002','L2'),('AR003','L3'),('AR004','L4'),('AR005','L5'))
        app=create_app(cfg,self.g)
        clients=[TestClient(app,base_url=CFG.public_origin,follow_redirects=False) for _ in range(6)]
        for i,c in enumerate(clients,1):
            self.assertEqual(c.get('/state').status_code,401)
            r=c.get('/auth/start')
            auth_state=parse_qs(urlparse(r.headers['location']).query)['state'][0]
            self.assertEqual(c.get('/auth/callback',params={'code':str(i),'state':auth_state}).status_code,303)
        c=clients[0]
        st=c.get('/state').json()
        self.assertTrue(st['operatorSelection'])
        self.assertFalse(st['operatorSelected'])
        self.assertEqual(st['operators'],[f'Operator {i}' for i in range(1,6)])
        self.assertEqual(c.post('/warehouse',headers=self.headers,json={'warehouse':'wmwhse5'}).status_code,409)
        self.assertEqual(self.g.pull_calls,0)
        self.assertEqual(c.post('/operator',headers=self.headers,json={'operator':'Administrator'}).status_code,400)
        for i,c in enumerate(clients[:5],1):
            r=c.post('/operator',headers=self.headers,json={'operator':f'Operator {i}'})
            self.assertEqual(r.status_code,200,r.text)
            self.assertEqual(r.json()['username'],f'Operator {i}')
            self.assertTrue(r.json()['operatorSelected'])
            # Even a different valid label cannot start concurrently.
            blocked=clients[5].post('/operator',headers=self.headers,json={'operator':f'Operator {i%5+1}'})
            self.assertEqual(blocked.status_code,409)
            self.assertIn('sign out',blocked.json()['detail'])
            self.assertEqual(c.post('/warehouse',headers=self.headers,json={'warehouse':'wmwhse5'}).status_code,200)
            if i==1:
                self.assertEqual(c.post('/pull',headers=self.headers,json={'warehouse':'wmwhse5'}).status_code,200)
            a=c.post('/event',headers=self.headers,json={'action':'next','warehouse':'wmwhse5'}).json()
            self.assertEqual(a['location'],f'AR00{i}')
            for action,value in [('scan',f'AR00{i}'),('scan',f'L{i}'),('finish','')]:
                a=c.post('/event',headers=self.headers,json={'action':action,'value':value,
                    'warehouse':'wmwhse5','location':a['location'],'revision':a['revision']}).json()
            self.assertTrue(a['completion']['posted'] is False)
            self.assertEqual(c.post('/logout',headers=self.headers).status_code,200)
        self.assertEqual(clients[5].post('/operator',headers=self.headers,json={'operator':'Operator 1'}).status_code,200)
        self.assertEqual(self.g.submissions,[])

    def test_direct_pilot_label_uses_oauth_without_identity_endpoint(self):
        cfg=replace(CFG,operator_selection=True,direct_pilot=True,read_only=False,matched_only=True,
                    completed_task_status='',identity_url='',allow_all_authenticated=True)
        app=create_app(cfg,self.g)
        self.c=TestClient(app,base_url=CFG.public_origin,follow_redirects=False)
        self.g.denied=True  # identity endpoint must not be called
        self.login()
        st=self.c.get('/state').json()
        self.assertTrue(st['directPilot'])
        self.assertFalse(st['operatorSelected'])
        self.assertEqual(self.c.post('/operator',headers=self.headers,json={'operator':'Operator 1'}).status_code,200)
        self.g.pull_denied=True
        self.assertEqual(self.c.post('/warehouse',headers=self.headers,json={'warehouse':'wmwhse5'}).status_code,403)
        self.g.pull_denied=False
        self.assertEqual(self.c.post('/warehouse',headers=self.headers,json={'warehouse':'wmwhse5'}).status_code,200)

    def test_test_operator_mode_cannot_start_outbound(self):
        app=create_app(replace(CFG,operator_selection=True,read_only=False),self.g)
        c=TestClient(app,base_url=CFG.public_origin)
        self.assertEqual(c.get('/health').status_code,503)

class DirectPilotTests(unittest.TestCase):
    def setUp(self):
        self.cfg=replace(CFG,matched_only=True,direct_pilot=True,completed_task_status='',
                         operator_selection=True,warehouse_api_prefix='EXAMPLE_SCE_0_',identity_url='',allow_all_authenticated=True)
        self.source=rows(('AR001','L1'),('AR001','L2'))
        for i,t in enumerate(self.source):
            t['editdate']='2026-12-30T12:30:00.000+00:00'
            t['qty']=22 if i==0 else 56
        self.inventory={}
        for t in self.source:
            self.inventory[t['fromid']]=dict(lot=t['lot'],loc=t['fromloc'],id=t['fromid'],sku=t['sku'],
                                            storerkey=t['storerkey'],qty=t['qty'],whseid='wmwhse5')
        self.writes=[]
        self.calls=[]
        self.fail_create=False
        self.fail_post=False
        self.fail_second=False
        self.bad_task_key=False
        self.fail_status=False
        self.bad_quantity_ack=False
        self.g=Gateway(self.cfg,httpx.Client(transport=httpx.MockTransport(self.handler)))
        snapshot=normalize(self.source,'wmwhse5')
        self.body={'event':'location.completed','event_id':'evt1','warehouse':'wmwhse5','location':'AR001',
                   'operator':{'subject':'test:'+'a'*43,'username':'Operator 1'},'count':2,
                   'counted':['L1','L2'],'moves':[],'missing':[],'found':{},
                   'tasks':[x['original'] for x in snapshot.values()]}
    def handler(self,req):
        import json
        self.calls.append((req.method,req.url.path))
        self.assertEqual(req.headers['Authorization'],'Bearer abc')
        path=req.url.path
        if path=='/identity':
            return httpx.Response(200,json={'subject':'u1','username':'actual@example.test',
                                           'tenant':'DEM','roles':['SmartCount-Operator']})
        self.assertIn('/EXAMPLE_SCE_0_wmwhse5/',path)
        if path.endswith('/tasks/list'):
            return httpx.Response(200,json=[t for t in self.source if t['status']=='0'])
        if '/inventory/' in path:
            return httpx.Response(200,json=self.inventory[path.rsplit('/',1)[1]])
        if '/tasks/' in path:
            return httpx.Response(200,json=next(t for t in self.source if t['taskdetailkey']==path.rsplit('/',1)[1]))
        if '/sproceduremaps/json/' in path:
            p=json.loads(req.content)
            self.assertEqual(p['caller'],'')
            q=p['jsonParameters']; key=q['taskdetailkey']
            t=next(t for t in self.source if t['taskdetailkey']==key)
            self.assertEqual(q,{'taskdetailkey':key,'storerkey':t['storerkey'],'sku':t['sku'],
                'lot':t['lot'],'loc':t['fromloc'],'id':t['fromid'],'qty':str(t['qty']),
                'packkey':t['packkey'],'uom':t['uom'],'chkdigit':'','itrnkey':'','transactionkey':''})
            proc=path.rsplit('/',1)[1]
            self.writes.append((proc,key,p))
            if proc=='NSPRFTCC01':
                if self.fail_create or (self.fail_second and key=='T2'):
                    return httpx.Response(200,json={'returnCode':'0','resultSet':[]})
                return httpx.Response(200,json={'returnCode':'1','resultSet':[{'loc':q['loc'],'uom':q['uom'],
                    'PackKey':q['packkey'],'Qty':'999' if self.bad_quantity_ack else q['qty']}]})
            self.assertEqual(proc,'NSPRFTCC02')
            if self.fail_post:return httpx.Response(500)
            if not self.fail_status:t['status']='90'
            return httpx.Response(200,json={'returnCode':'1','resultSet':[{'taskkey':'WRONG' if self.bad_task_key else key}]})
        self.fail('Unexpected request '+path)
    def test_two_tasks_post_original_key_and_qty_with_blank_caller(self):
        self.assertTrue(self.g.submit('abc',self.body)['accepted'])
        self.assertEqual([(p,k) for p,k,_ in self.writes],
                         [('NSPRFTCC01','T1'),('NSPRFTCC02','T1'),('NSPRFTCC01','T2'),('NSPRFTCC02','T2')])
        self.assertEqual([t['status'] for t in self.source],['90','90'])
        self.assertEqual([self.inventory[x]['qty'] for x in ('L1','L2')],[22,56])
        with self.assertRaises(GatewayError) as error:self.g.submit('abc',self.body)
        self.assertTrue(error.exception.review_required)
        self.assertEqual(len(self.writes),4)
    def test_changed_inventory_no_procedure_write(self):
        self.inventory['L2']['qty']=57
        with self.assertRaises(GatewayError) as error:self.g.submit('abc',self.body)
        self.assertTrue(error.exception.review_required)
        self.assertEqual(self.writes,[])
    def test_changed_task_snapshot_no_write(self):
        self.source[1]['editdate']='2026-12-30T13:00:00.000+00:00'
        with self.assertRaises(GatewayError) as error:self.g.submit('abc',self.body)
        self.assertTrue(error.exception.review_required)
        self.assertEqual(self.writes,[])
    def test_identity_mismatch_and_variance_no_write(self):
        for b in ({**self.body,'operator':{'subject':'other','username':'Operator 1'}},
                  {**self.body,'counted':['L1','UNKNOWN']},
                  {**self.body,'missing':['L2']}):
            with self.assertRaises(GatewayError):self.g.submit('abc',b)
        self.assertEqual(self.writes,[])
    def test_create_failure_blocks_post_and_replay(self):
        self.fail_create=True
        for i in range(2):
            with self.assertRaises(GatewayError) as error:self.g.submit('abc',self.body)
            self.assertTrue(error.exception.review_required)
        self.assertEqual([(p,k) for p,k,_ in self.writes],[('NSPRFTCC01','T1')])
    def test_wrong_create_acknowledgement_blocks_post(self):
        self.bad_quantity_ack=True
        with self.assertRaises(GatewayError) as error:self.g.submit('abc',self.body)
        self.assertTrue(error.exception.review_required)
        self.assertEqual(len(self.writes),1)
    def test_post_failure_never_retries(self):
        self.fail_post=True
        for i in range(2):
            with self.assertRaises(GatewayError) as error:self.g.submit('abc',self.body)
            self.assertTrue(error.exception.review_required)
        self.assertEqual(len(self.writes),2)
    def test_partial_location_requires_reconciliation(self):
        self.fail_second=True
        with self.assertRaises(GatewayError) as error:self.g.submit('abc',self.body)
        self.assertTrue(error.exception.review_required)
        self.assertEqual([(p,k) for p,k,_ in self.writes],
                         [('NSPRFTCC01','T1'),('NSPRFTCC02','T1'),('NSPRFTCC01','T2')])
        self.assertEqual([t['status'] for t in self.source],['90','0'])
    def test_wrong_post_acknowledgement_blocks_next_task(self):
        self.bad_task_key=True
        with self.assertRaises(GatewayError) as error:self.g.submit('abc',self.body)
        self.assertTrue(error.exception.review_required)
        self.assertEqual(len(self.writes),2)
    def test_completion_not_verified_blocks_next_task(self):
        self.fail_status=True
        with self.assertRaises(GatewayError) as error:self.g.submit('abc',self.body)
        self.assertTrue(error.exception.review_required)
        self.assertEqual(len(self.writes),2)
    def test_queue_retains_review_and_rejects_retry(self):
        self.fail_post=True
        q=Queue(self.g,'wmwhse5',matched_only=True)
        user=('test:'+'a'*43,'Operator 1','abc')
        q.pull(user)
        a=q.event(Event(action='next'),user)
        for action,value in [('scan','AR001'),('scan','L1'),('scan','L2'),('finish','')]:
            a=q.event(Event(action=action,value=value,location=a['location'],revision=a['revision']),user)
        self.assertTrue(a['reviewRequired'])
        self.assertTrue(a['pending'])
        self.assertFalse(a['completed'])
        for action in ('retry','release'):
            a=q.event(Event(action=action,location=a['location'],revision=a['revision']),user)
            self.assertTrue(a['reviewRequired'])
        self.assertTrue(q.state(user)['reviewRequired'])
        self.assertEqual(len(self.writes),2)
    def test_optional_completed_status_still_supported(self):
        g=Gateway(replace(self.cfg,completed_task_status='90'),self.g.client)
        self.assertTrue(g.submit('abc',self.body)['accepted'])
        self.assertEqual(len(self.writes),4)
    def test_unapproved_label_mode_no_write(self):
        g=Gateway(replace(self.cfg,allow_all_authenticated=False),self.g.client)
        with self.assertRaises(GatewayError):g.submit('abc',self.body)
        self.assertEqual(self.calls,[])
    def test_read_only_direct_pilot_never_writes(self):
        g=Gateway(replace(self.cfg,read_only=True),self.g.client)
        with self.assertRaises(GatewayError):g.submit('abc',self.body)
        self.assertEqual(self.calls,[])

class ConfigTests(unittest.TestCase):
    def test_roleless_mode_explicit_and_default_fail_closed(self):
        env={'SMARTCOUNT_ORIGIN':'https://smartcount.test','INFOR_AUTHORIZE_URL':'https://infor.test/auth',
             'INFOR_TOKEN_URL':'https://infor.test/token','INFOR_CLIENT_ID':'client','INFOR_CLIENT_SECRET':'secret',
             'INFOR_IDENTITY_URL':'https://infor.test/user','INFOR_TENANT':'DEM','WMS_WAREHOUSE':'wmwhse5',
             'WMS_BASE_URL':'https://infor.test/wms','WMS_RESULT_URL':'https://infor.test/result'}
        with patch.dict(os.environ,env,clear=True):
            with self.assertRaisesRegex(ValueError,'INFOR_OPERATOR_ROLE'): Config.from_env()
            os.environ['INFOR_ALLOW_ALL_AUTHENTICATED']='true'
            self.assertTrue(Config.from_env().allow_all_authenticated)
            self.assertEqual(Config.from_env().role,'')
            os.environ['INFOR_ALLOW_ALL_AUTHENTICATED']='invalid'
            with self.assertRaises(ValueError): Config.from_env()
            os.environ['INFOR_ALLOW_ALL_AUTHENTICATED']='false'
            os.environ['INFOR_OPERATOR_ROLE']='Existing-WMS-Role'
            self.assertFalse(Config.from_env().allow_all_authenticated)
            self.assertEqual(Config.from_env().role,'Existing-WMS-Role')
    def test_inbound_only_default_and_warehouse_allowlist(self):
        env={'SMARTCOUNT_ORIGIN':'https://smartcount.test','INFOR_AUTHORIZE_URL':'https://infor.test/auth',
             'INFOR_TOKEN_URL':'https://infor.test/token','INFOR_CLIENT_ID':'client','INFOR_CLIENT_SECRET':'secret',
             'INFOR_IDENTITY_URL':'https://infor.test/user','INFOR_TENANT':'DEM','WMS_WAREHOUSES':'wmwhse5,wmwhse6',
             'WMS_BASE_URL':'https://infor.test/wms','INFOR_ALLOW_ALL_AUTHENTICATED':'true'}
        with patch.dict(os.environ,env,clear=True):
            cfg=Config.from_env()
            self.assertTrue(cfg.read_only)
            self.assertTrue(cfg.matched_only)
            self.assertEqual(cfg.submit_url,'')
            self.assertEqual(cfg.allowed_warehouses,('wmwhse5','wmwhse6'))
            os.environ['WMS_WAREHOUSES']='wmwhse5,WMWHSE5'
            with self.assertRaises(ValueError): Config.from_env()
            os.environ['WMS_WAREHOUSES']='wmwhse5'
            os.environ['SMARTCOUNT_READ_ONLY']='false'
            with self.assertRaisesRegex(ValueError,'WMS_RESULT_URL'): Config.from_env()


    def test_direct_pilot_label_requires_approved_access_and_matched_only(self):
        env={'SMARTCOUNT_ORIGIN':'https://smartcount.test','INFOR_AUTHORIZE_URL':'https://infor.test/auth',
             'INFOR_TOKEN_URL':'https://infor.test/token','INFOR_CLIENT_ID':'client','INFOR_CLIENT_SECRET':'secret',
             'INFOR_TENANT':'DEM','WMS_WAREHOUSE':'wmwhse5','WMS_BASE_URL':'https://infor.test/wms',
             'SMARTCOUNT_OPERATOR_SELECTION':'true','SMARTCOUNT_READ_ONLY':'false',
             'SMARTCOUNT_DIRECT_WMS_PILOT':'true','INFOR_ALLOW_ALL_AUTHENTICATED':'true'}
        with patch.dict(os.environ,env,clear=True):
            cfg=Config.from_env()
            self.assertEqual(cfg.identity_url,'')
            self.assertEqual(cfg.completed_task_status,'')
            os.environ['INFOR_ALLOW_ALL_AUTHENTICATED']='false'
            with self.assertRaisesRegex(ValueError,'INFOR_ALLOW_ALL_AUTHENTICATED'):Config.from_env()
            os.environ['INFOR_ALLOW_ALL_AUTHENTICATED']='true'
            self.assertTrue(cfg.operator_selection)
            self.assertTrue(cfg.direct_pilot)
            self.assertFalse(cfg.read_only)
            self.assertEqual(cfg.submit_url,'')
            os.environ['SMARTCOUNT_MATCHED_ONLY']='false'
            with self.assertRaisesRegex(ValueError,'SMARTCOUNT_MATCHED_ONLY'): Config.from_env()

    def test_warehouse_api_prefix_config(self):
        env={'SMARTCOUNT_ORIGIN':'https://smartcount.test','INFOR_AUTHORIZE_URL':'https://infor.test/auth',
             'INFOR_TOKEN_URL':'https://infor.test/token','INFOR_CLIENT_ID':'client','INFOR_CLIENT_SECRET':'secret',
             'INFOR_TENANT':'DEM','WMS_WAREHOUSES':'wmwhse1,wmwhse5','WMS_BASE_URL':'https://infor.test/wms',
             'SMARTCOUNT_OPERATOR_SELECTION':'true','SMARTCOUNT_READ_ONLY':'true'}
        with patch.dict(os.environ,env,clear=True):
            self.assertEqual(Config.from_env().warehouse_api_prefix,'')
            os.environ['WMS_WAREHOUSE_API_PREFIX']='TENANT_SCE_PRD_0_'
            cfg=Config.from_env()
            self.assertEqual(cfg.warehouse_api_prefix,'TENANT_SCE_PRD_0_')
            self.assertEqual(cfg.allowed_warehouses,('wmwhse1','wmwhse5'))
            for invalid in ('foo/bar_','foo?bar_','prefix','x'*128+'_'):
                os.environ['WMS_WAREHOUSE_API_PREFIX']=invalid
                with self.assertRaisesRegex(ValueError,'WMS_WAREHOUSE_API_PREFIX'):
                    Config.from_env()

    def test_operator_selection_skips_identity_url_only_for_inbound(self):
        env={'SMARTCOUNT_ORIGIN':'https://smartcount.test','INFOR_AUTHORIZE_URL':'https://infor.test/auth',
             'INFOR_TOKEN_URL':'https://infor.test/token','INFOR_CLIENT_ID':'client','INFOR_CLIENT_SECRET':'secret',
             'INFOR_TENANT':'DEM','WMS_WAREHOUSE':'wmwhse5','WMS_BASE_URL':'https://infor.test/wms',
             'SMARTCOUNT_OPERATOR_SELECTION':'true','SMARTCOUNT_READ_ONLY':'true'}
        with patch.dict(os.environ,env,clear=True):
            cfg=Config.from_env()
            self.assertTrue(cfg.operator_selection)
            self.assertEqual(cfg.identity_url,'')
            self.assertEqual(cfg.role,'')
            self.assertTrue(cfg.read_only)
            os.environ['SMARTCOUNT_READ_ONLY']='false'
            with self.assertRaisesRegex(ValueError,'requires SMARTCOUNT_READ_ONLY'):Config.from_env()
            os.environ['SMARTCOUNT_READ_ONLY']='true'
            os.environ['SMARTCOUNT_OPERATOR_SELECTION']='false'
            os.environ['INFOR_ALLOW_ALL_AUTHENTICATED']='true'
            with self.assertRaisesRegex(ValueError,'INFOR_IDENTITY_URL'):Config.from_env()

class GatewayTests(unittest.TestCase):
    def test_roleless_identity_same_tenant_only(self):
        profile={'subject':'u1','username':'operator','tenant':'DEM'}
        def gateway(cfg):
            return Gateway(cfg,httpx.Client(transport=httpx.MockTransport(lambda req:httpx.Response(200,json=profile))))
        with self.assertRaises(GatewayError): gateway(CFG).user('token')
        cfg=replace(CFG,role='',allow_all_authenticated=True)
        self.assertEqual(gateway(cfg).user('token'),('u1','operator'))
        profile['tenant']='OTHER'
        with self.assertRaises(GatewayError) as err: gateway(cfg).user('token')
        self.assertEqual(err.exception.status,403)
        profile['tenant']='DEM'
        profile['subject']=''
        with self.assertRaises(GatewayError): gateway(cfg).user('token')

    def test_wms_api_filter_and_delegated_token(self):
        def handler(req):
            import json
            self.assertEqual(req.headers['Authorization'],'Bearer abc')
            self.assertTrue(req.url.path.endswith('/wmwhse5/tasks/list'))
            self.assertEqual(json.loads(req.content),{'tasktype':'CC','status':'0'})
            return httpx.Response(200,json=rows(('AR001','L1'),('AR001',' '),('AR002',None)))
        g=Gateway(CFG,httpx.Client(transport=httpx.MockTransport(handler)))
        pulled=g.pull('abc')
        self.assertEqual(set(pulled),{'T1'})
        self.assertEqual(pulled['T1']['fromid'],'L1')
    def test_full_database_path_keeps_short_warehouse_identity(self):
        import json
        prefix='EXAMPLE_DEM_WMS_SCE_PRD_0_'
        base='https://infor.test/EXAMPLE_DEM/WM/wmwebservice_rest'
        paths=[]
        def handler(req):
            self.assertEqual(req.method,'POST')
            self.assertEqual(req.headers['Authorization'],'Bearer abc')
            self.assertEqual(json.loads(req.content),{'tasktype':'CC','status':'0'})
            paths.append(req.url.path)
            warehouse=req.url.path.split('/')[-3].removeprefix(prefix)
            source=rows(('AR001','L1'),('AR001',' '),('AR002',None))
            for row in source: row['whseid']=warehouse
            return httpx.Response(200,json=source)
        g=Gateway(replace(CFG,wms_base=base,warehouse_api_prefix=prefix,
                          warehouses=('wmwhse5','wmwhse2'),read_only=True),
                  httpx.Client(transport=httpx.MockTransport(handler)))
        for warehouse in ('wmwhse5','wmwhse2'):
            data=g.for_warehouse(warehouse).pull('abc')
            self.assertEqual(set(data),{'T1'})
            self.assertEqual(data['T1']['original']['whseid'],warehouse)
            self.assertEqual(data['T1']['fromid'],'L1')
        self.assertEqual(paths,[f'/EXAMPLE_DEM/WM/wmwebservice_rest/{prefix}{w}/tasks/list'
                                for w in ('wmwhse5','wmwhse2')])

    def test_read_only_gateway_blocks_submission_without_network(self):
        def forbidden(req):
            self.fail('Network request must never occur in read-only submission')
        g=Gateway(replace(CFG,read_only=True),httpx.Client(transport=httpx.MockTransport(forbidden)))
        with self.assertRaises(GatewayError) as error:
            g.submit('abc',{'event_id':'expected'})
        self.assertEqual(error.exception.status,403)

    def test_read_only_queue_recount_does_not_post(self):
        g=FakeGateway(rows(('AR001','L1'),('AR001','L2')))
        q=Queue(g,CFG.warehouse,read_only=True)
        user=USERS[0]
        q.pull(user)
        def evt(action,st=None,value=''):
            st=st or {}
            return q.event(Event(action=action,value=value,location=st.get('location'),revision=st.get('revision',0)),user)
        a=evt('next')
        a=evt('scan',a,'AR001')
        a=evt('scan',a,'L1')
        a=evt('finish',a)
        self.assertEqual(a['attempt'],2)
        a=evt('scan',a,'L1')
        a=evt('finish',a)
        self.assertTrue(a['completed'])
        self.assertEqual(a['completion']['attempts'],2)
        self.assertIn('NOT posted',a['message'])
        self.assertEqual(g.submissions,[])

    def test_matched_only_gateway_defense_and_outbound_ack(self):
        calls=[]
        def handler(req):
            import json
            body=json.loads(req.content)
            calls.append(body)
            self.assertEqual(req.headers['Authorization'],'Bearer abc')
            self.assertEqual(req.headers['Idempotency-Key'],body['event_id'])
            return httpx.Response(200,json={'accepted':True,'event_id':body['event_id']})
        g=Gateway(replace(CFG,matched_only=True),httpx.Client(transport=httpx.MockTransport(handler)))
        body={'event':'location.completed','event_id':'evt1','warehouse':'wmwhse5',
              'location':'AR001','count':2,'tasks':rows(('AR001','L1'),('AR001','L2')),
              'counted':['L1','L2'],'moves':[],'missing':[],'found':{}}
        for changes in ({'counted':['L1']},{'found':{'X':'UNKNOWN'}},{'missing':['L2']},
                        {'moves':[{'kind':'MISSING','id':'L2'}]},{'counted':['L1','L2','X']},
                        {'tasks':rows(('AR001','L1'),('AR001',''))},{'warehouse':'wmwhse6'}):
            with self.assertRaises(GatewayError):g.submit('abc',{**body,**changes})
        self.assertEqual(calls,[])
        self.assertTrue(g.submit('abc',body)['accepted'])
        self.assertEqual(len(calls),1)

    def test_ack_required(self):
        g=Gateway(CFG,httpx.Client(transport=httpx.MockTransport(lambda req:httpx.Response(200,json={'accepted':True,'event_id':'wrong'}))))
        with self.assertRaises(GatewayError):g.submit('abc',{'event_id':'expected'})
    def test_invalid_tasks_rejected(self):
        invalid=rows(('AR001','L1'));invalid[0]['status']='90'
        with self.assertRaises(GatewayError):normalize(invalid,CFG.warehouse)

if __name__=='__main__':unittest.main()
