"""Single-process, volatile queue; all changes serialized under one lock."""
import copy, hashlib, json, threading, time
from fastapi import HTTPException
from engine import Event, apply, fresh, check
from integration import GatewayError, is_fully_matched

class Queue:
    def __init__(self, gateway, warehouse, lease_seconds=1800, read_only=False, matched_only=False):
        self.gateway=gateway
        self.warehouse=warehouse
        self.read_only=read_only
        self.matched_only=matched_only
        self.lock=threading.RLock()
        self.s=fresh()
        self.inventory={}
        self.tasks={}
        self.seen={}
        self.held={}
        self.pending={}
        self.rev=0
        self.groups={}
        self.pulled=False
        self.lease_seconds=lease_seconds
        self.message='Pull cycle count tasks to begin.'

    def _touch(self,loc):
        if loc in self.s['jobs']:
            self.s['jobs'][loc]['revision']=self.rev
            self.s['jobs'][loc]['touched']=time.monotonic()

    def _expire(self):
        for loc,j in list(self.s['jobs'].items()):
            if loc not in self.pending and time.monotonic()-j.get('touched',0)>self.lease_seconds:
                del self.s['jobs'][loc]
                self.rev+=1

    def _done(self):
        return {x['location'] for x in self.s['results']}

    def _active(self):
        return bool(self.s['jobs'] or self.pending or set(self.inventory)-{'LOSTCASE'}-self._done())

    def _view(self,user,loc=None,message='',summary=None):
        subject, name, token = user
        job=self.s['jobs'].get(loc,{})
        return dict(username=name,role='operator',revision=job.get('revision',self.rev),location=loc,
                    taskRows=[{k:v for k,v in t.items() if k in ('taskdetailkey','fromloc')} for t in self.tasks.values() if t['fromloc']==loc],
                    taskLabel='CC-'+str(1001+sorted(set(self.inventory)-{'LOSTCASE'}).index(loc)) if loc else '',
                    rfLocations=[],completed=summary is not None,completion=summary,
                    escalated=False,routeDone=self.pulled and not self._active(),
                    pulled=self.pulled,pending=loc in self.pending,reviewRequired=bool(self.pending.get(loc,{}).get('review_required')),held=len(self.held),
                    deferredCount=sum(bool(r.get('deferred')) for r in self.s['results']),
                    message=message or self.message,confirmed=job.get('confirmed',False),
                    scans=list(job.get('scans',[])),attempt=job.get('attempt',1))

    def state(self,user):
        with self.lock:
            self._expire()
            loc=next((l for l,j in self.s['jobs'].items() if j['owner']==user[0]),None)
            return self._view(user,loc,self.pending.get(loc,{}).get('review_required') or ('Resume your existing count.' if loc else self.message))

    def _add(self,incoming,revision,reset=False):
        # Build all changes in a temporary copy; validation errors never
        # partially import or change active reservations.
        s=fresh() if reset else copy.deepcopy(self.s)
        inv={} if reset else copy.deepcopy(self.inventory)
        tasks={} if reset else copy.deepcopy(self.tasks)
        groups={} if reset else copy.deepcopy(self.groups)
        held={} if reset else copy.deepcopy(self.held)
        seen=copy.deepcopy(self.seen)
        done={x['location'] for x in s['results']}
        locked=set(s['jobs'])|done|{x['fromloc'] for x in held.values()}
        pos={lpn:loc for loc,lpns in inv.items() for lpn in lpns}
        n=0
        for k,t in incoming.items():
            loc=t['fromloc']; lpn=t['fromid']
            if k in seen:
                old=seen[k]
                check(all(old.get(f)==t.get(f) for f in ('fromloc','fromid','sku','lot','storerkey','uom','qty','packkey')),
                      'WMS task changed. Review it in WMS before counting.')
                continue
            seen[k]=t
            if loc in locked:
                held[k]=t
                continue
            if lpn:
                check(pos.get(lpn,loc)==loc,'WMS returned an LPN at more than one location.')
                pos[lpn]=loc
            lpns=inv.setdefault(loc,[])
            if lpn and lpn not in lpns: lpns.append(lpn)
            tasks[k]=t
            if revision not in groups.setdefault(loc,[]): groups[loc].append(revision)
            n+=1
        self.s,self.inventory,self.tasks,self.groups,self.held,self.seen=s,inv,tasks,groups,held,seen
        return n

    def pull(self,user):
        with self.lock:
            self._expire()
            check(not any(j['owner']==user[0] for j in self.s['jobs'].values()),'Finish or release your current location first.')
            incoming=self.gateway.pull(user[2])
            self.rev+=1
            reset=not self._active()
            if reset:
                # Re-query WMS for a new route. Previously held task IDs must
                # be reconsidered only if they are still pending in WMS.
                previous=self.seen
                deferred={r['location'] for r in self.s['results'] if r.get('deferred')}
                self.seen={} if self.read_only else {k:v for k,v in previous.items() if k not in self.held and v['fromloc'] not in deferred}
                try: n=self._add(incoming,self.rev,True)
                except Exception:
                    self.seen=previous
                    raise
            else:
                n=self._add(incoming,self.rev)
            # Drop metadata for acknowledged old tasks once WMS no longer
            # returns them. Active tasks and held tasks remain protected.
            keep=set(incoming)|set(self.tasks)|set(self.held)
            self.seen={k:v for k,v in self.seen.items() if k in keep}
            self.pulled=True
            self.message=f'Pulled {len(incoming)} pending tasks. Added {n}.'
            if self.held: self.message+=f' {len(self.held)} tasks need a fresh pull after the current route.'
            return self._view(user,message=self.message)

    def _submit(self,user,loc):
        if self.read_only: raise GatewayError('Inbound-only mode: WMS submission disabled.',403)
        pending=self.pending[loc]
        if self.matched_only and not is_fully_matched(pending['body'],self.warehouse):
            raise GatewayError('Matched-only mode blocked a non-matching result.',403)
        # Never recompute the final count or change its event ID on retry.
        try:
            self.gateway.submit(user[2],pending['body'])
        except GatewayError as exc:
            self.s['jobs'][loc]['touched']=time.monotonic()
            if exc.review_required:
                pending['review_required']=str(exc)
            raise
        # Merge only the acknowledged result and its movement deltas into
        # the current queue; other operators' intervening scans stay intact.
        result=pending['result']
        for move in result['moves']:
            barcode=move['id']
            if move['kind']=='MISSING': self.s.setdefault('lost_locks',{})[barcode]=loc
            elif move['kind']=='FOUND_FROM_LOSTCASE': self.s.get('lost_locks',{}).pop(barcode,None)
            if move['source']!='UNKNOWN': self.s.setdefault('positions',{})[barcode]=move['target']
        self.s['results'].append(result)
        del self.s['jobs'][loc]
        del self.pending[loc]
        self.rev+=1
        summary=dict(location=loc,caseCount=len(result['counted']),attempts=result['attempts'],moves=result['moves'],posted=True)
        self.message=loc+' submitted to WMS.'
        return self._view(user,message=self.message,summary=summary)

    def event(self,event,user):
        with self.lock:
            self._expire()
            subject,name,token=user
            if event.action not in {'next','scan','finish','release','retry'}:
                raise HTTPException(403,'Operator action not permitted.')
            if not self.pulled: raise HTTPException(409,'Pull cycle count tasks first.')
            if event.action=='next':
                own=next((l for l,j in self.s['jobs'].items() if j['owner']==subject),None)
                if own in self.pending: return self._view(user,own,self.pending[own].get('review_required') or 'WMS acknowledgement pending. Retry submission.')
                new=Event(action='select',value=own) if own else event
                s=copy.deepcopy(self.s)
                s['location']=None
                s=apply(s,new,subject,self.inventory,list(self.tasks.values()))
                self.s=s
                self.rev+=1
                loc=s['location']
                self._touch(loc)
                self.s['location']=None
                return self._view(user,loc,s['message'])
            loc=event.location
            job=self.s['jobs'].get(loc)
            check(job is not None and job['owner']==subject and job['revision']==event.revision,
                  'Location changed. Choose a direction to resume your own count.')
            if loc in self.pending:
                if self.pending[loc].get('review_required'):
                    return self._view(user,loc,self.pending[loc]['review_required'])
                check(event.action=='retry','WMS acknowledgement pending. Retry submission; do not recount or release.')
                try: return self._submit(user,loc)
                except GatewayError as exc: return self._view(user,loc,str(exc)+('' if exc.review_required else ' Retry submission.'))
            check(event.action!='retry','No pending WMS submission.')
            # An unacknowledged movement reserves the affected LPNs globally
            # until reconciliation, so another location cannot post them.
            pending_ids={m['id'] for p in self.pending.values() for m in p['result']['moves']}
            if event.action=='scan' and job.get('confirmed') and event.value.strip().upper() in pending_ids:
                raise HTTPException(409,'This LPN has an unacknowledged WMS movement.')
            if event.action=='finish' and pending_ids.intersection(self.inventory[loc]+job['scans']):
                raise HTTPException(409,'A related WMS movement is awaiting acknowledgement.')
            s=copy.deepcopy(self.s)
            s['location']=loc
            s=apply(s,event,subject,self.inventory,list(self.tasks.values()))
            if event.action=='finish' and s['location'] is None:
                result=s['results'][-1]
                if self.read_only:
                    # Test both count and recount rules locally, never send a
                    # result to WMS and never report external acknowledgement.
                    self.s=s
                    self.rev+=1
                    summary=dict(location=loc,caseCount=len(result['counted']),attempts=result['attempts'],moves=result['moves'],posted=False)
                    self.message=loc+' test count complete. NOT posted to WMS.'
                    return self._view(user,message=self.message,summary=summary)
                # deterministic event ID across retries and restarts for
                # the same task snapshot and exact counted set.
                tasks=[t['original'] for t in self.tasks.values() if t['fromloc']==loc]
                identity=[self.warehouse,loc,sorted((t['taskdetailkey'],t.get('editdate','')) for t in tasks),result['counted']]
                event_id=hashlib.sha256(json.dumps(identity,separators=(',',':')).encode()).hexdigest()
                body=dict(event='location.completed',event_id=event_id,warehouse=self.warehouse,
                          operator=dict(subject=subject,username=name),count=len(tasks),tasks=tasks,
                          location=loc,attempts=result['attempts'],counted=result['counted'],
                          missing=result['missing'],found=result['found'],moves=result['moves'],
                          history=result['history'],batch_ids=self.groups.get(loc,[]))
                if self.matched_only and not is_fully_matched(body,self.warehouse):
                    # Do not commit the speculative LOSTCASE/found/movement
                    # deltas calculated by the count engine. Defer only this
                    # location in the current route; every WMS task remains
                    # pending and can be fetched again on a fresh pull.
                    del self.s['jobs'][loc]
                    self.s['results'].append(dict(location=loc,deferred=True,counted=[],found={},moves=[],
                                                  deferred_result=result))
                    self.rev+=1
                    self.message=loc+' variance deferred. NOT posted to WMS; tasks remain pending.'
                    summary=dict(location=loc,caseCount=len(result['counted']),attempts=result['attempts'],
                                 moves=result['moves'],posted=False,deferred=True)
                    return self._view(user,message=self.message,summary=summary)
                self.pending[loc]={'body':body,'result':result}
                # Keep existing revision until ack so the current screen
                # may retry. UI gets a pending state even on failed delivery.
                try: return self._submit(user,loc)
                except GatewayError as exc:
                    return self._view(user,loc,str(exc)+('' if exc.review_required else ' Retry submission.'))
            self.s=s
            self.rev+=1
            self._touch(s['location'])
            self.s['location']=None
            return self._view(user,(loc if loc in self.s['jobs'] else None),s['message'])
