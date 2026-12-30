"""Delegated Infor ION API calls. No credentials/data written to disk."""
import re, json, threading
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from urllib.parse import quote
import httpx

def is_fully_matched(body,warehouse):
    """Only exact membership of every eligible task LPN may be posted."""
    if not isinstance(body,dict) or body.get('event')!='location.completed' or body.get('warehouse')!=warehouse:
        return False
    loc=body.get('location')
    tasks=body.get('tasks')
    counted=body.get('counted')
    if (not isinstance(loc,str) or not loc or not isinstance(tasks,list) or not tasks
        or not isinstance(counted,list) or body.get('count')!=len(tasks)
        or body.get('missing')!=[] or body.get('found')!={} or body.get('moves')!=[]):
        return False
    expected=set()
    keys=set()
    for t in tasks:
        if not isinstance(t,dict):return False
        lpn=t.get('fromid')
        key=t.get('taskdetailkey')
        if (not isinstance(lpn,str) or not lpn.strip() or lpn!=lpn.strip()
            or not isinstance(key,str) or not key or key in keys
            or t.get('fromloc')!=loc or str(t.get('whseid','')).lower()!=warehouse.lower()
            or t.get('tasktype')!='CC' or t.get('status')!='0'):
            return False
        expected.add(lpn)
        keys.add(key)
    return (all(isinstance(x,str) for x in counted) and len(set(counted))==len(counted)
            and set(counted)==expected)

class GatewayError(Exception):
    def __init__(self, message, status=502, review_required=False):
        super().__init__(message)
        self.status=status
        self.review_required=review_required

class Gateway:
    def __init__(self, cfg, client=None):
        self.cfg=cfg
        self._direct_lock=threading.RLock()
        self._attempted=set()
        self.client=client or httpx.Client(timeout=httpx.Timeout(20,connect=5),follow_redirects=False,trust_env=False)

    def for_warehouse(self, warehouse):
        return Gateway(replace(self.cfg,warehouse=warehouse),self.client)

    def _json(self, method, url, **kwargs):
        try:
            with self.client.stream(method,url,**kwargs) as r:
                if r.status_code in (401,403):
                    raise GatewayError('Infor authentication or access expired. Sign in again or contact your Infor administrator.',r.status_code)
                if not 200<=r.status_code<300:
                    raise GatewayError(f'Infor returned HTTP {r.status_code}.')
                raw=bytearray()
                for chunk in r.iter_bytes():
                    raw.extend(chunk)
                    if len(raw)>8_000_000: raise GatewayError('Infor response exceeds the allowed size.')
                return json.loads(raw)
        except (httpx.HTTPError, ValueError, RecursionError) as exc:
            raise GatewayError('Unable to confirm the Infor response. Check connection and try again.') from exc

    def token(self, code, verifier):
        data=dict(grant_type='authorization_code',code=code,redirect_uri=self.cfg.redirect_uri,
                  client_id=self.cfg.client_id,client_secret=self.cfg.client_secret)
        if verifier: data['code_verifier']=verifier
        return self._json('POST',self.cfg.token_url,data=data)

    def user(self, token):
        # The identity endpoint must be an approved ION endpoint that obtains
        # the caller identity from the validated delegated access token.
        body=self._json('GET',self.cfg.identity_url,headers={'Authorization':'Bearer '+token})
        if not isinstance(body,dict): raise GatewayError('Unexpected Infor identity response.')
        subject=body.get('subject')
        name=body.get('username')
        roles=body.get('roles')
        if body.get('tenant')!=self.cfg.tenant:
            raise GatewayError('Your Infor user belongs to a different tenant.',403)
        if not self.cfg.allow_all_authenticated and (not self.cfg.role or not isinstance(roles,list) or self.cfg.role not in roles):
            raise GatewayError('Your Infor user does not have the SmartCount operator role.',403)
        if not isinstance(subject,str) or not re.fullmatch(r'[A-Za-z0-9_.@:-]{1,128}',subject) or not isinstance(name,str) or not re.fullmatch(r'[A-Za-z0-9_.@ -]{1,128}',name):
            raise GatewayError('Infor identity response is missing a valid user identity.')
        return subject,name

    def _warehouse_url(self):
        api_warehouse=self.cfg.warehouse_api_prefix+self.cfg.warehouse
        return f'{self.cfg.wms_base}/{quote(api_warehouse,safe="")}'

    def pull(self, token):
        # SCE-WM-REST-API.json: POST /{warehouse}/tasks/list -> TaskDetailDTO[]
        # Some tenants require the full database name in the API path,
        # but return the short warehouse code in TaskDetailDTO.whseid.
        url=self._warehouse_url()+"/tasks/list"
        rows=self._json('POST',url,json={'tasktype':'CC','status':'0'},headers={'Authorization':'Bearer '+token})
        return normalize(rows,self.cfg.warehouse)

    def submit(self,token,body):
        if self.cfg.read_only or (self.cfg.operator_selection and not self.cfg.direct_pilot): raise GatewayError('Inbound-only mode: WMS submission disabled.',403)
        if self.cfg.matched_only and not is_fully_matched(body,self.cfg.warehouse):
            raise GatewayError('Matched-only mode: variance or incomplete task snapshot cannot be submitted.',403)
        if self.cfg.direct_pilot:
            return self._submit_direct(token,body)
        # Approved location-level receiver must map LPN presence/variance
        # into WMS transactions, revalidate the WMS snapshot, and deduplicate
        # the stable event ID. No guessed inventory adjustment is executed.
        ack=self._json('POST',self.cfg.submit_url,json=body,headers={
            'Authorization':'Bearer '+token,'Idempotency-Key':body['event_id']})
        if not isinstance(ack,dict) or ack.get('event_id')!=body['event_id'] or ack.get('accepted') is not True:
            raise GatewayError('WMS completion was not acknowledged. Count is retained for retry.')
        return ack

    def _inventory_quantity(self, token, task):
        path='/inventory/'+'/'.join(quote(task[k],safe='') for k in ('lot','fromloc','fromid'))
        row=self._json('GET',self._warehouse_url()+path,headers={'Authorization':'Bearer '+token})
        if not isinstance(row,dict):
            raise GatewayError('Unexpected inventory response.',review_required=True)
        fields={'lot':'lot','loc':'fromloc','id':'fromid','sku':'sku','storerkey':'storerkey'}
        if any(str(row.get(k,'')).strip()!=task[v] for k,v in fields.items()) or str(row.get('whseid','')).lower()!=self.cfg.warehouse.lower():
            raise GatewayError('Inventory identity differs from the original LPN task.',review_required=True)
        try:
            live=Decimal(str(row.get('qty')))
            expected=Decimal(task['qty'])
            if not live.is_finite() or live!=expected or live<=0: raise InvalidOperation
        except (InvalidOperation,TypeError,ValueError,KeyError):
            raise GatewayError('Current WMS quantity differs from the original positive task quantity.',review_required=True)
        return live

    def _submit_direct(self, token, body):
        # DEM-only opt-in, never substitute a test label for the actual caller.
        # Each WMS task is an independent two-procedure write; a partially
        # committed location requires manual reconciliation, not automatic retry.
        if (self.cfg.read_only or not self.cfg.matched_only or
            self.cfg.completed_task_status in ('0','1') or
            not is_fully_matched(body,self.cfg.warehouse)):
            raise GatewayError('Direct procedure pilot requires fully matched tasks.',403,True)
        with self._direct_lock:
            operator=body.get('operator',{})
            if not isinstance(operator,dict):
                raise GatewayError('Count session missing.',403,True)
            if self.cfg.operator_selection:
                # Operator labels are local to a server-created OAuth session;
                # they are never asserted as WMS usernames. The API gateway
                # enforces the real delegated token on every request.
                if (not self.cfg.allow_all_authenticated or
                    not re.fullmatch(r'test:[A-Za-z0-9_-]{43}',str(operator.get('subject',''))) or
                    operator.get('username') not in tuple(f'Operator {i}' for i in range(1,6))):
                    raise GatewayError('Approved delegated operator session required.',403,True)
            else:
                subject,name=self.user(token)
                if operator.get('subject')!=subject or operator.get('username')!=name:
                    raise GatewayError('Verified Infor caller does not match the count session.',403,True)
            tasks=sorted(body['tasks'],key=lambda t:t['taskdetailkey'])
            keys={t['taskdetailkey'] for t in tasks}
            if keys & self._attempted:
                raise GatewayError('A procedure write was already attempted for these tasks. Reconcile in WMS.',409,True)
            required=('taskdetailkey','storerkey','sku','lot','fromloc','fromid','qty','packkey','uom','editdate')
            identities=set()
            for t in tasks:
                if any(not isinstance(t.get(k),str) or not t[k].strip() for k in required):
                    raise GatewayError('Required original task metadata is missing. Review in WMS.',409,True)
                identity=tuple(t[k] for k in ('lot','fromloc','fromid'))
                if identity in identities:
                    raise GatewayError('Duplicate inventory identity in the same count. Review in WMS.',409,True)
                identities.add(identity)
            # Verify the complete current location snapshot before any write.
            live={k:v['original'] for k,v in self.pull(token).items() if v['fromloc']==body['location']}
            if set(live)!=keys or any(live[t['taskdetailkey']]!=t for t in tasks):
                raise GatewayError('Pending WMS tasks changed since pull. Review the location in WMS.',409,True)
            for t in tasks: self._inventory_quantity(token,t)
            headers={'Authorization':'Bearer '+token}
            for t in tasks:
                key=t['taskdetailkey']
                try:
                    # Recheck this task and inventory just before each write.
                    current=self._json('GET',self._warehouse_url()+'/tasks/'+quote(key,safe=''),headers=headers)
                    if (not isinstance(current,dict) or str(current.get('whseid','')).lower()!=self.cfg.warehouse.lower()
                        or normalize([current],self.cfg.warehouse).get(key,{}).get('original')!=t):
                        raise GatewayError('Original task changed before posting.',409,True)
                    self._inventory_quantity(token,t)
                    payload={'caller':'','jsonParameters':{
                        'taskdetailkey':key,'storerkey':t['storerkey'],'sku':t['sku'],'lot':t['lot'],
                        'loc':t['fromloc'],'chkdigit':'','id':t['fromid'],'qty':t['qty'],
                        'packkey':t['packkey'],'uom':t['uom'],'itrnkey':'','transactionkey':''}}
                    self._attempted.add(key)
                    a=self._json('POST',self._warehouse_url()+'/sproceduremaps/json/NSPRFTCC01',headers=headers,json=payload)
                    results=a.get('resultSet') if isinstance(a,dict) else None
                    if (not isinstance(a,dict) or str(a.get('returnCode'))!='1' or not isinstance(results,list)
                            or len(results)!=1 or not isinstance(results[0],dict)):
                        raise GatewayError('Count-detail creation was not acknowledged.')
                    r=results[0]
                    try:
                        if (str(r.get('loc','')).strip()!=t['fromloc'] or str(r.get('uom','')).strip()!=t['uom']
                                or str(r.get('PackKey','')).strip()!=t['packkey'] or Decimal(str(r.get('Qty')))!=Decimal(t['qty'])):
                            raise InvalidOperation
                    except (InvalidOperation,ValueError,TypeError):
                        raise GatewayError('Count-detail acknowledgement differs from the submitted task.')
                    b=self._json('POST',self._warehouse_url()+'/sproceduremaps/json/NSPRFTCC02',headers=headers,json=payload)
                    results=b.get('resultSet') if isinstance(b,dict) else None
                    if (not isinstance(b,dict) or str(b.get('returnCode'))!='1' or not isinstance(results,list)
                            or len(results)!=1 or not isinstance(results[0],dict) or str(results[0].get('taskkey'))!=key):
                        raise GatewayError('Posting acknowledgement does not match the original task key.')
                    # NSPRFTCC02 is the posting operation; never call a
                    # separate task-completion API or require a guessed status.
                    if key in self.pull(token):
                        raise GatewayError('Posted task is still in the pending WMS list.')
                    if self.cfg.completed_task_status:
                        completed=self._json('GET',self._warehouse_url()+'/tasks/'+quote(key,safe=''),headers=headers)
                        if (not isinstance(completed,dict) or str(completed.get('taskdetailkey'))!=key
                            or str(completed.get('whseid','')).lower()!=self.cfg.warehouse.lower()
                            or str(completed.get('status'))!=self.cfg.completed_task_status):
                            raise GatewayError('Configured WMS completion status could not be verified.')
                    self._inventory_quantity(token,t)
                except GatewayError as exc:
                    if self._attempted.intersection(keys):
                        raise GatewayError('Procedure outcome may be partial or unconfirmed. Verify task '+key+
                                           ' and all location tasks in WMS before continuing.',409,True) from exc
                    raise
            return {'event_id':body['event_id'],'accepted':True}

    def revoke(self,token):
        if self.cfg.revoke_url:
            try:
                self.client.post(self.cfg.revoke_url,data={'token':token},auth=(self.cfg.client_id,self.cfg.client_secret))
            except httpx.HTTPError:
                pass

def normalize(rows, warehouse):
    """Normalize documented list response, rejecting unexpected/partial data."""
    if not isinstance(rows,list) or len(rows)>5000:
        raise GatewayError('Expected a complete WMS task list of at most 5000 rows.')
    result={}
    for r in rows:
        if not isinstance(r,dict): raise GatewayError('Invalid WMS task row.')
        if str(r.get('tasktype','')).upper()!='CC' or str(r.get('status',''))!='0':
            raise GatewayError('WMS returned non-pending cycle count rows. Check list filter.')
        if r.get('whseid') and str(r['whseid']).lower()!=warehouse.lower():
            raise GatewayError('WMS returned tasks for another warehouse.')
        if str(r.get('deleted','0')) not in ('0','False','false','None'):
            raise GatewayError('WMS returned a deleted task.')
        # LPN-only cycle counting: ignore location-only rows returned by WMS.
        from_lpn=r.get('fromid')
        if from_lpn is None or (isinstance(from_lpn,str) and not from_lpn.strip()):
            continue
        t={}
        for key in ('taskdetailkey','storerkey','sku','lot','fromloc','fromid','uom','packkey','editdate'):
            v=r.get(key)
            if v is not None and not isinstance(v,str): raise GatewayError('Unexpected task field type.')
            v=(v or '').strip()
            if len(v)>100 or (v and not re.fullmatch(r'[A-Za-z0-9_./:@+ -]+',v)):
                raise GatewayError('Invalid task field '+key)
            t[key]=v
        for k in ('fromloc','fromid'):
            t[k]=t[k].upper()
            if t[k] and not re.fullmatch(r'[A-Z0-9][A-Z0-9_./:-]{0,63}',t[k]):
                raise GatewayError('Invalid location or LPN.')
        if not t['fromloc'] or t['fromloc']=='LOSTCASE' or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',t['taskdetailkey']):
            raise GatewayError('Task key or reserve location is invalid.')
        if r.get('qty') is not None:
            try:
                q=Decimal(str(r['qty']))
                if not q.is_finite() or q<0 or q.adjusted()>12 or q.as_tuple().exponent < -6: raise InvalidOperation
                t['qty']=format(q,'f')
            except (InvalidOperation,ValueError):
                raise GatewayError('Invalid WMS quantity metadata.')
        # Original task metadata for submission, not an invented operator quantity.
        t['original']={**t,'whseid':warehouse,'tasktype':'CC','status':'0'}
        k=t['taskdetailkey']
        if k in result and result[k]!=t: raise GatewayError('Conflicting duplicate task key.')
        result[k]=t
    return result
