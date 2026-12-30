"""Delegated Infor ION API calls. No credentials/data written to disk."""
import re, json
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
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status=status

class Gateway:
    def __init__(self, cfg, client=None):
        self.cfg=cfg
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

    def pull(self, token):
        # SCE-WM-REST-API.json: POST /{warehouse}/tasks/list -> TaskDetailDTO[]
        # Some tenants require the full database name in the API path,
        # but return the short warehouse code in TaskDetailDTO.whseid.
        api_warehouse=self.cfg.warehouse_api_prefix+self.cfg.warehouse
        url=f'{self.cfg.wms_base}/{quote(api_warehouse,safe="")}/tasks/list'
        rows=self._json('POST',url,json={'tasktype':'CC','status':'0'},headers={'Authorization':'Bearer '+token})
        return normalize(rows,self.cfg.warehouse)

    def submit(self,token,body):
        if self.cfg.read_only or self.cfg.operator_selection: raise GatewayError('Inbound-only mode: WMS submission disabled.',403)
        if self.cfg.matched_only and not is_fully_matched(body,self.cfg.warehouse):
            raise GatewayError('Matched-only mode: variance or incomplete task snapshot cannot be submitted.',403)
        # Approved location-level receiver must map LPN presence/variance
        # into WMS transactions, revalidate the WMS snapshot, and deduplicate
        # the stable event ID. No guessed inventory adjustment is executed.
        ack=self._json('POST',self.cfg.submit_url,json=body,headers={
            'Authorization':'Bearer '+token,'Idempotency-Key':body['event_id']})
        if not isinstance(ack,dict) or ack.get('event_id')!=body['event_id'] or ack.get('accepted') is not True:
            raise GatewayError('WMS completion was not acknowledged. Count is retained for retry.')
        return ack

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
