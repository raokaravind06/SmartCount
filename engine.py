"""Original SmartCount counting rules, extracted from MultiOperator-Fix."""
import re
from fastapi import HTTPException
from pydantic import BaseModel, Field

class Event(BaseModel):
    action: str
    value: str = Field(default="", max_length=64)
    location: str | None = None
    revision: int = 0
    warehouse: str | None = Field(default=None,max_length=48)

def check(ok,message):
    if not ok: raise HTTPException(409,message)

def fresh():
    return dict(location=None, jobs={}, results=[], message="Choose Forward or Reverse to start counting.")

def apply(s, e, name, inventory, tasks):
    route={x for x in inventory if x!='LOSTCASE'}
    if e.action=='next':
        finished={r['location'] for r in s['results']}
        code=next((x for x in sorted(route,reverse=e.value=='reverse') if x not in finished and x not in s['jobs']),None)
        if code is None:
            s.update(location=None,message='No available locations')
            return s
        e=Event(action='select',value=code,revision=e.revision)
    known={x:k for k,v in inventory.items() for x in v}

    known.update({k:'LOSTCASE' for k in s.get('lost_locks',{})})
    # Confirmed local movements supersede the original import for this
    # batch only. Keep the imported snapshot unchanged.
    known.update(s.get('positions',{}))
    code = e.value.strip().upper()
    if e.action == "back":
        s.update(location=None,message="Select a location. Your scans are saved.")
        return s
    if e.action == "select":
        if code not in route or any(r["location"]==code for r in s["results"]):
            raise HTTPException(400,"Select an unfinished location.")
        # A username may own only one unfinished reservation. The process()
        # transaction serializes this check and allocation with all imports.
        other=next((x for x,j in s["jobs"].items() if x!=code and j["owner"]==name and not j.get("escalated")),None)
        if other:
            raise HTTPException(409,"Resume your existing location using Direction of travel.")
        s["location"]=code
        job=s["jobs"].setdefault(code,dict(owner=name,attempt=1,scans=[],previous=None))
        if job["owner"]!=name:
            raise HTTPException(409,"Location is already in progress. Refresh the list.")
        check(not job.get('escalated'),'Location cannot be counted')
        job["confirmed"]=False
        s["message"]="Scan the location barcode to confirm."
        return s
    loc=s["location"]
    if not loc:
        raise HTTPException(400,"Choose a location first.")
    job=s["jobs"][loc]
    check(not job.get('escalated'),'Location cannot be counted')
    if e.action=='release':
        del s['jobs'][loc]
        s.update(location=None,message='Location released')
        return s
    if not job.get("confirmed"):
        if e.action!="scan" or code!=loc:
            raise HTTPException(400,"Scan the correct location first.")
        job["confirmed"]=True
        s["message"]="Location confirmed. Scan each case once."
        return s
    if e.action == "scan":
        for scanned_at, other in s["jobs"].items():
            if code in other["scans"]:
                raise HTTPException(400, f"{code} already scanned at {scanned_at}.")
        if code==loc:raise HTTPException(400,'Location already confirmed')
        problem=s.get('blocked',{}).get(code)
        if problem and (problem not in ('allocated','picked') or known.get(code)!=loc):
            raise HTTPException(400,'LPN '+problem)
        if code not in known and not re.fullmatch(r"[A-Z0-9][A-Z0-9_./:@+ -]{0,63}",code):
            raise HTTPException(400,"Check barcode format")
        for result in s["results"]:
            if code in result["found"] or code in result["counted"]:
                raise HTTPException(400, f"{code} already scanned at {result['location']}.")
        job["scans"].append(code)
        s["message"] = code + " recorded."
    elif e.action == "finish":
        # LPN presence only. Preserve the result schema without inventing a unit count.
        amounts={}
        actual = sorted(job["scans"])
        expected = {x for x in inventory[loc] if known[x]==loc}
        missing = sorted(expected-set(actual))
        extra = sorted(set(actual)-expected)
        job.setdefault('history',[]).append(dict(scans=actual,quantities=amounts,missing=missing,extra=extra))
        # First pass requires exact membership. Recounts compare consecutive scan sets.
        repeated = actual == job["previous"]
        first_match = job["attempt"] == 1 and len(actual) == len(expected) and not missing and not extra
        if not first_match and not repeated and job["attempt"] < 4:
            job.update(previous=actual,previous_amounts=amounts,attempt=job["attempt"]+1,scans=[])
            s["message"]="Recount required"
        else:
            moves=[dict(kind='MISSING',id=x,source=loc,target='LOSTCASE') for x in missing]
            moves.extend(dict(kind='FOUND_FROM_LOSTCASE' if known.get(x)=='LOSTCASE' else 'FOUND_EXTRA',id=x,source=known.get(x,'UNKNOWN'),target=loc) for x in extra)
            for move in moves:
                barcode=move['id']
                if move['kind']=='MISSING':
                    s.setdefault('lost_locks',{})[barcode]=loc
                    move['locked']=True
                elif move['kind']=='FOUND_FROM_LOSTCASE':
                    s.get('lost_locks',{}).pop(barcode,None)
                if move['source']!='UNKNOWN':
                    s.setdefault('positions',{})[barcode]=move['target']
            results = s["results"] + [dict(location=loc, counter=name, quantities=amounts, attempts=job["attempt"], counted=actual,
                moves=moves,history=job['history'],missing=missing, found={x:known.get(x,'UNKNOWN') for x in extra})]
            del s["jobs"][loc]
            s.update(location=None,results=results,message=loc+" count complete; awaiting WMS.")
    else:
        raise HTTPException(400,"Invalid event.")
    return s

