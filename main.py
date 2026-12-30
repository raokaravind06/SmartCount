"""SmartCount: Infor-delegated identity, memory-only counting, single worker."""
import base64, hashlib, os, secrets, threading, time, logging, re
from pathlib import Path
from urllib.parse import urlencode
from fastapi import FastAPI, HTTPException, Depends, Request, Query
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.exceptions import RequestValidationError
from html import escape
from config import Config
from pydantic import BaseModel, Field
from engine import Event
from integration import Gateway, GatewayError
from queue_state import Queue

ROOT=Path(__file__).resolve().parent
SESSION='__Host-smartcount'
PREAUTH='__Host-smartcount-auth'
OPERATOR_LABELS=tuple(f'Operator {n}' for n in range(1,6))

class OperatorSelection(BaseModel):
    operator: str = Field(min_length=1,max_length=32)

class WarehouseSelection(BaseModel):
    warehouse: str = Field(min_length=1,max_length=48)

def create_app(cfg=None, gateway=None):
    app=FastAPI(title='SmartCount',docs_url=None,redoc_url=None,openapi_url=None)
    if cfg is None:
        try: cfg=Config.from_env()
        except ValueError as exc:
            msg=str(exc)
            # Only expose a checked environment-variable name in private logs.
            logging.getLogger('uvicorn.error').warning('SmartCount configuration required: %s',
                msg if re.fullmatch(r'Missing setting [A-Z0-9_]+',msg) else 'invalid setting value (check environment)')
            cfg=None
    if cfg and cfg.operator_selection and not cfg.read_only and not cfg.direct_pilot:
        logging.getLogger('uvicorn.error').warning('SmartCount operator selection requires read-only mode')
        cfg=None
    if cfg and cfg.direct_pilot and not cfg.read_only and (not cfg.matched_only or not cfg.identity_url or not cfg.completed_task_status or cfg.completed_task_status in ('0','1')):
        logging.getLogger('uvicorn.error').warning('SmartCount direct pilot requires matched-only, verified identity and a completed task status')
        cfg=None
    gateway=gateway or (Gateway(cfg) if cfg else None)
    queues={}
    if cfg:
        for wh in cfg.allowed_warehouses:
            wh_gateway=gateway if wh==cfg.warehouse else gateway.for_warehouse(wh)
            queues[wh]=Queue(wh_gateway,wh,read_only=cfg.read_only,matched_only=cfg.matched_only)
    app.state.queues=queues # internal only
    sessions={}
    flows={}
    authlock=threading.RLock()
    routing_lock=threading.RLock()

    def fail_config():
        if not cfg: raise HTTPException(503,'SmartCount is not configured. Contact your Infor/Azure administrator.')

    def cleanup():
        now=time.monotonic()
        for store in (sessions,flows):
            for k,v in list(store.items()):
                if v['expires']<=now:del store[k]

    def lookup(request):
        with authlock:
            cleanup()
            return sessions.get(request.cookies.get(SESSION,''))

    def authorized(request:Request):
        fail_config()
        s=lookup(request)
        if not s:raise HTTPException(401,'Infor session expired. Open SmartCount again.')
        return s['subject'],s['name'],s['token']

    def mutation(request:Request,user=Depends(authorized)):
        if request.headers.get('X-SmartCount-Request')!='1':
            raise HTTPException(403,'Invalid application request.')
        origin=request.headers.get('origin')
        if origin and origin!=cfg.public_origin:
            raise HTTPException(403,'Invalid request origin.')
        return user

    @app.middleware('http')
    async def private_responses(request, call_next):
        response=await call_next(request)
        response.headers['Cache-Control']='no-store'
        response.headers['Referrer-Policy']='no-referrer'
        response.headers['X-Content-Type-Options']='nosniff'
        # Explicit configurable portal origin; otherwise launch in a new
        # window from Infor. Only the configured origin may embed the app.
        if cfg and cfg.portal_origin:
            response.headers['Content-Security-Policy']="frame-ancestors "+cfg.portal_origin
        else:
            response.headers['Content-Security-Policy']="frame-ancestors 'none'"
            response.headers['X-Frame-Options']='DENY'
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_input(request,exc):
        return JSONResponse(status_code=422,content={'detail':'Invalid input. Check required fields.'})

    @app.exception_handler(GatewayError)
    async def integration_error(request,exc):
        return JSONResponse(status_code=exc.status,content={'detail':str(exc)})

    @app.get('/health')
    def health():
        if not cfg:return JSONResponse(status_code=503,content={'status':'configuration-required'})
        return {'status':'ok'}

    @app.get('/')
    def page(request:Request):
        fail_config()
        if not lookup(request):return RedirectResponse('/auth/start',status_code=303)
        return FileResponse(ROOT/'index.html',media_type='text/html')

    @app.get('/auth/start')
    def start():
        fail_config()
        browser=secrets.token_urlsafe(32)
        state=secrets.token_urlsafe(32)
        verifier=secrets.token_urlsafe(64) if cfg.pkce else ''
        with authlock:
            cleanup()
            if len(flows)>=2000:raise HTTPException(503,'Too many pending sign-ins. Try again later.')
            flows[browser]={'state':state,'verifier':verifier,'expires':time.monotonic()+300}
        params={'response_type':'code','client_id':cfg.client_id,'redirect_uri':cfg.redirect_uri,'state':state}
        if cfg.scope:params['scope']=cfg.scope
        if verifier:
            params['code_challenge']=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
            params['code_challenge_method']='S256'
        separator='&' if '?' in cfg.authorize_url else '?'
        resp=RedirectResponse(cfg.authorize_url+separator+urlencode(params),status_code=303)
        resp.set_cookie(PREAUTH,browser,max_age=300,path='/',secure=True,httponly=True,samesite='lax')
        return resp

    @app.get('/auth/callback')
    def callback(request:Request,code:str=Query('',max_length=4096),state:str=Query('',max_length=256),error:str=Query('',max_length=256)):
        fail_config()
        with authlock:
            cleanup()
            flow=flows.pop(request.cookies.get(PREAUTH,''),None)
        if not flow or not secrets.compare_digest(state,flow['state']) or not code or error:
            return HTMLResponse('<h2>Infor sign-in was not completed.</h2><a href="/auth/start">Try again</a>',status_code=400)
        try:
            data=gateway.token(code,flow['verifier'])
            token=data.get('access_token') if isinstance(data,dict) else None
            if not isinstance(token,str) or not token or len(token)>16000 or any(ord(c)<33 for c in token):
                raise GatewayError('Infor did not return a valid access token.')
            if str(data.get('token_type','Bearer')).lower()!='bearer':
                raise GatewayError('Infor returned an unsupported token type.')
            try: life=min(7200,max(0,int(data.get('expires_in',3600))-15))
            except (ValueError,TypeError): raise GatewayError('Invalid token expiry.')
            if life<1:raise GatewayError('Infor access token already expired.')
            if cfg.operator_selection and cfg.read_only:
                # Labels are not an asserted Infor identity. Each authenticated
                # OAuth session receives a unique, private reservation owner.
                # WMS reads still require the delegated warehouse permission.
                subject,name='test:'+secrets.token_urlsafe(32),''
            else:
                subject,name=gateway.user(token)
                if cfg.operator_selection: name=''  # display label only; actual caller rechecked at posting
        except GatewayError as exc:
            return HTMLResponse('<h2>SmartCount access unavailable</h2><p>'+escape(str(exc))+'</p><a href="/auth/start">Try again</a>',status_code=exc.status)
        sid=secrets.token_urlsafe(32)
        with authlock:
            cleanup()
            if len(sessions)>=2000:raise HTTPException(503,'Too many active sessions.')
            sessions.pop(request.cookies.get(SESSION,''),None)
            sessions[sid]={'subject':subject,'name':name,'token':token,'expires':time.monotonic()+life,'warehouse':None}
        resp=RedirectResponse('/',status_code=303)
        resp.set_cookie(SESSION,sid,max_age=life,path='/',secure=True,httponly=True,samesite='lax')
        resp.delete_cookie(PREAUTH,path='/',secure=True,httponly=True,samesite='lax')
        return resp

    def decorated(result,warehouse):
        return {**result,'warehouse':warehouse,'warehouses':list(queues),'readOnly':cfg.read_only,'matchedOnly':cfg.matched_only,
                'operatorSelection':cfg.operator_selection,'directPilot':cfg.direct_pilot and not cfg.read_only,'operators':list(OPERATOR_LABELS) if cfg.operator_selection else [],
                'operatorSelected':not cfg.operator_selection or result.get('username') in OPERATOR_LABELS}

    def require_operator(request):
        session=lookup(request)
        if not session: raise HTTPException(401,'Infor session expired. Open SmartCount again.')
        if cfg.operator_selection and session['name'] not in OPERATOR_LABELS:
            raise HTTPException(409,'Select a test operator first.')
        return session

    def warehouse_for(request):
        session=lookup(request)
        if not session: raise HTTPException(401,'Infor session expired. Open SmartCount again.')
        return session.get('warehouse')

    def queue_for(request):
        require_operator(request)
        warehouse=warehouse_for(request)
        if warehouse not in queues: raise HTTPException(409,'Select a warehouse first.')
        return warehouse,queues[warehouse]

    def other_reservation(user,warehouse):
        # All routing operations using this check hold the app routing lock.
        for wh,q in queues.items():
            if wh==warehouse: continue
            with q.lock:
                q._expire()
                if any(j['owner']==user[0] for j in q.s['jobs'].values()):
                    raise HTTPException(409,'Resume or release your active count in its warehouse before switching.')

    @app.get('/state')
    def state(request:Request,user=Depends(authorized)):
        with routing_lock:
            warehouse=warehouse_for(request)
            if warehouse not in queues:
                return decorated({'username':user[1],'location':None,'pulled':False,'pending':False,
                    'scans':[],'taskRows':[],'attempt':1,'confirmed':False,'routeDone':False},None)
            return decorated(queues[warehouse].state(user),warehouse)

    @app.post('/operator')
    def select_operator(data:OperatorSelection,request:Request,user=Depends(mutation)):
        if not cfg.operator_selection: raise HTTPException(403,'Test operator selection is not enabled.')
        if data.operator not in OPERATOR_LABELS: raise HTTPException(400,'Choose Operator 1 through Operator 5.')
        with routing_lock,authlock:
            session=lookup(request)
            if not session:raise HTTPException(401,'Infor session expired. Open SmartCount again.')
            if session['name'] and session['name']!=data.operator:
                raise HTTPException(409,'Sign out before selecting a different test operator.')
            if any(other is not session and other['name'] in OPERATOR_LABELS for other in sessions.values()):
                raise HTTPException(409,'Another test operator is active. Ask them to sign out first.')
            session['name']=data.operator
            selected=(session['subject'],session['name'],session['token'])
            return state(request,selected)

    @app.post('/warehouse')
    def select_warehouse(data:WarehouseSelection,request:Request,user=Depends(mutation)):
        require_operator(request)
        warehouse=data.warehouse
        if warehouse not in queues: raise HTTPException(400,'Choose a configured warehouse.')
        with routing_lock:
            other_reservation(user,warehouse)
            queue=queues[warehouse]
            # Verify this user's delegated access before exposing any shared
            # task data. Discard the read result; the Pull button imports tasks.
            queue.gateway.pull(user[2])
            with authlock:
                session=lookup(request)
                if not session: raise HTTPException(401,'Infor session expired. Open SmartCount again.')
                session['warehouse']=warehouse
            return decorated(queue.state(user),warehouse)

    @app.post('/pull')
    def pull(data:WarehouseSelection,request:Request,user=Depends(mutation)):
        with routing_lock:
            warehouse,queue=queue_for(request)
            if data.warehouse!=warehouse: raise HTTPException(409,'Warehouse changed. Refresh the application.')
            other_reservation(user,warehouse)
            return decorated(queue.pull(user),warehouse)

    @app.post('/event')
    def event(data:Event,request:Request,user=Depends(mutation)):
        with routing_lock:
            warehouse,queue=queue_for(request)
            if data.warehouse!=warehouse: raise HTTPException(409,'Warehouse changed. Refresh the application.')
            other_reservation(user,warehouse)
            return decorated(queue.event(data,user),warehouse)

    @app.post('/logout')
    def logout(request:Request,user=Depends(mutation)):
        with routing_lock:
            with authlock:
                s=sessions.pop(request.cookies.get(SESSION,''),None)
            if s and cfg.operator_selection:
                # Test reservations are tied to this browser session, so an
                # explicit sign-out discards them; never touches WMS.
                for q in queues.values():
                    with q.lock:
                        for loc,job in list(q.s['jobs'].items()):
                            if job['owner']==s['subject'] and loc not in q.pending:
                                del q.s['jobs'][loc]
                                q.rev+=1
        if s: gateway.revoke(s['token'])
        response=JSONResponse({'ok':True})
        response.delete_cookie(SESSION,path='/',secure=True,httponly=True,samesite='lax')
        return response

    return app

app=create_app()
