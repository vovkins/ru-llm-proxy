#!/usr/bin/env python3
"""Offline, read-only cache audit for ru-llm-proxy v0.7.6. Python >=3.9."""
import argparse
import base64
import collections
import csv
import datetime as dt
import io
import json
import os
from pathlib import Path
import re
import statistics as stats
import subprocess
import sys
import zipfile

UTC = dt.timezone.utc
MAX_BYTES = 4 * 1024 * 1024
MAX_DB = 20000
ID = re.compile(r"[A-Za-z0-9_:/+.=-]{1,4096}")
WRAPPER = re.compile(r"litellm:custom_llm_provider:[^;]+;model_id:[^;]+;response_id:(resp_[A-Za-z0-9_+/=-]+)")
FIELDS = {"session", "turn", "ts_utc", "response_id", "litellm_call_id",
          "input_tokens", "cached_tokens", "total_ms"}
class AuditError(Exception):
    pass

def require(ok, why):
    if not ok:
        raise AuditError(why)

def read_client(path):
    require(path.is_file() and path.stat().st_size <= MAX_BYTES, "input_size_or_path")
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            entries = [v for v in archive.infolist() if v.filename.split("/")[-1] == "requests.csv"]
            require(len(entries) == 1 and entries[0].file_size <= MAX_BYTES, "zip_requests_csv")
            with archive.open(entries[0]) as file:
                raw = file.read(MAX_BYTES + 1)
    else:
        raw = path.read_bytes()
    require(len(raw) <= MAX_BYTES, "csv_too_large")
    src = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""), delimiter=";", strict=True)
    require(src.fieldnames and FIELDS <= set(src.fieldnames)
            and len(set(src.fieldnames)) == len(src.fieldnames), "csv_columns")
    data = []
    for r in src:
        require(len(data) < 600 and None not in r, "csv_row_limit_or_shape")
        require(all(ID.fullmatch(r[k] or "") for k in ("session","response_id","litellm_call_id")), "csv_id")
        stamp = dt.datetime.fromisoformat(r["ts_utc"].replace("Z", "+00:00"))
        require(stamp.tzinfo is not None and stamp.utcoffset() == dt.timedelta(), "csv_utc")
        for k in ("turn","input_tokens","cached_tokens","total_ms"):
            r[k] = int(r[k])
        require(0 <= r["cached_tokens"] <= r["input_tokens"] <= 10**7 and r["input_tokens"] > 0
                and 1 <= r["turn"] <= 10000 and 0 <= r["total_ms"] <= 3600000, "csv_range")
        data.append({**{k:r[k] for k in FIELDS}, "at":stamp.timestamp()})
    require(data and max(x["at"] for x in data)-min(x["at"] for x in data) <= 7200, "csv_time_span")
    for fields in [("response_id",),("litellm_call_id",),("session","turn")]:
        require(len({tuple(x[f] for f in fields) for x in data}) == len(data), "csv_duplicate")
    data.sort(key=lambda r:(r["session"],r["turn"]))
    require(all(p["session"]!=r["session"] or p["at"]<r["at"] for p,r in zip(data,data[1:])), "csv_turn_order")
    return data

def family(value):
    if not isinstance(value,str) or not ID.fullmatch(value):
        return set()
    ids={value}
    for _ in range(3):
        if not value.startswith("resp_"):
            break
        try:
            body=base64.b64decode(value[5:],validate=True).decode("ascii")
        except (ValueError, UnicodeError):
            break
        found=WRAPPER.fullmatch(body)
        if not found:
            break
        value=found[1]
        ids.add(value)
    return ids

def command(args, data=None, timeout=18):
    try:
        res=subprocess.run(args,input=data,capture_output=True,timeout=timeout,check=False)
    except (OSError,subprocess.TimeoutExpired):
        raise AuditError("docker_unavailable_or_timeout") from None
    require(res.returncode==0,"docker_or_readonly_query_failed")
    return res.stdout

def docker_local():
    host=os.environ.get("DOCKER_HOST") if not os.environ.get("DOCKER_CONTEXT") else None
    if not host:
        host=command(["docker","context","inspect","--format","{{.Endpoints.docker.Host}}"]).decode().strip()
    require(host.startswith("unix:///"),"local_docker_required")
    return ["docker","--host",host]

def query(docker, lite, begin, end, check=False):
    # Only integer time bounds are interpolated. No client IDs go into SQL or argv.
    table = '"LiteLLM_SpendLogs"' if lite else "request_logs"
    col = '"startTime"' if lite else "requested_at"
    if lite:
        fields = """request_id AS rid,metadata::jsonb->>'litellm_call_id' AS call_id,
                    prompt_tokens AS i"""
    else:
        fields = """request_id AS rid, CASE WHEN account_id IS NOT NULL
                    THEN dense_rank() OVER (ORDER BY account_id) END AS a,
                    upstream_transport AS tr, status AS st, input_tokens AS i,
                    cached_input_tokens AS c, latency_ms AS ms, latency_first_token_ms AS ttft,
                    latency_bridge_queue_wait_ms AS queue, session_previous_gap_ms AS gap"""
    cond="false" if check else (f"{col} >= to_timestamp({int(begin)}) AND {col} < to_timestamp({int(end)})"
        + (" AND model IN ('gpt-6.2-sol','openai/gpt-6.2-sol')" if lite else " AND model='gpt-6.2-sol'"))
    sql=f"""BEGIN TRANSACTION READ ONLY;
SET LOCAL TIME ZONE 'UTC';
SET LOCAL search_path = pg_catalog,public;
SET LOCAL statement_timeout = '8s';
SET LOCAL lock_timeout = '1s';
SELECT row_to_json(t) FROM (SELECT {fields} FROM public.{table} WHERE {cond} LIMIT {MAX_DB+1}) t;
ROLLBACK;
"""
    box="ru-llm-proxy-db" if lite else "ru-llm-proxy-codex-lb-db"
    user="litellm" if lite else "codex_lb"
    line=('exec psql -w -X -qAt -v ON_ERROR_STOP=1 '
          '-U "${POSTGRES_USER:-'+user+'}" -d "${POSTGRES_DB:-'+user+'}"')
    output=command(docker+["exec","-i",box,"sh","-c",line],sql.encode())
    rows=[json.loads(x) for x in output.splitlines() if x]
    require(len(rows)<=MAX_DB,"db_row_limit")
    return rows

def associate(data,spend,lb):
    def lookup(rows,field,decode=False):
        idx=collections.defaultdict(set)
        for j,s in enumerate(rows):
            for key in family(s.get(field)) if decode else [s.get(field)]:
                if key:idx[key].add(j)
        return idx
    bycall=lookup(spend,"call_id")
    byresp=lookup(spend,"rid",True)
    bylb=lookup(lb,"rid",True)
    def gather(idx,keys):
        return set().union(*(idx.get(k,set()) for k in keys))
    out=[]
    used=collections.Counter()
    for x in data:
        keys=family(x["response_id"])
        candidates=bycall.get(x["litellm_call_id"],set()) | gather(byresp,keys)
        found=gather(bylb,keys)
        for n in candidates:
            found |= gather(bylb,family(spend[n]["rid"]))
            used[("s",n)]+=1
        for n in found:
            used[("l",n)]+=1
        out.append((candidates,found))
    matches=[]
    reasons=collections.Counter()
    for x,(sids,lids) in zip(data,out):
        x["lb"]=None
        if len(sids)>1 or len(lids)>1 or any(used[("s",v)]!=1 for v in sids) or any(used[("l",v)]!=1 for v in lids):
            reasons["ambiguous"]+=1
            continue
        if not lids:
            reasons["no_lb_match" if sids else "no_id_match"]+=1
            continue
        r=lb[next(iter(lids))]
        if r["st"]!="success":
            reasons["not_success"]+=1
            continue
        reasons["via_spend" if sids else "by_response_only"]+=1
        x["lb"]=r
        matches.append(x)
    return matches,dict(reasons)

def summary(rows,spend,lb):
    matched,reasons=associate(rows,spend,lb)
    n=lambda key:sum(x[key] for x in rows if x['turn']>1)
    def valid(r):
        return type(r["i"]) is int and type(r["c"]) is int and 0<=r["c"]<=r["i"] and r["i"]>0
    def trans(r):
        return r["tr"] if r["tr"] in ("http","websocket") else "unknown"
    def times(xs,field):
        values=[r[field] for r in xs if type(r[field]) is int and r[field]>=0]
        return {"n":len(values),"median":stats.median(values) if values else None}
    def group(xs):
        return dict(pairs=len(xs),hits95=sum(x["cached_tokens"]*100>=95*x["input_tokens"] for x in xs),
                    zero=sum(x["cached_tokens"]==0 for x in xs),
                    cached_pct=round(100*sum(x["cached_tokens"] for x in xs)/sum(x["input_tokens"] for x in xs),2) if xs else None)
    accounts=collections.defaultdict(set)
    for r in matched:
        if r["lb"]["a"] is not None:
            accounts[r["session"]].add(r["lb"]["a"])
    byid={(r["session"],r["turn"]):r for r in rows}
    pairs={k:[] for k in ["same","changed","unknown"]}
    breaks=0
    missing_previous=0
    for x in rows:
        if x["turn"]==1:continue
        prev=byid.get((x["session"],x["turn"]-1))
        a=prev["lb"] if prev else None
        b=x["lb"]
        if prev is None:missing_previous+=1
        if prev and prev["input_tokens"]*9>x["cached_tokens"]*10:breaks+=1
        key="unknown"
        if a and b and a["a"] is not None and b["a"] is not None:
            key="same" if a["a"]==b["a"] else "changed"
        pairs[key].append(x)
    logs=[m["lb"] for m in matched]
    valid_m=[y for y in matched if valid(y["lb"])]
    diffs=sum((x['input_tokens'],x['cached_tokens'])!=(x['lb']['i'],x['lb']['c']) for x in valid_m)
    incomplete=(len(matched)!=len(rows) or len(valid_m)!=len(rows) or pairs["unknown"] or
        any(r["a"] is None or trans(r)=="unknown" for r in logs))
    comparable=[y for y in matched if y["turn"]>1]
    def bridge_fields(r):
        seen=sum(type(r.get(k)) is int and r[k]>=0 for k in ("queue","gap"))
        return ("neither","one","both")[seen]
    warm=[x["lb"] for x in comparable]
    gap=[r["gap"] for r in warm if type(r.get("gap")) is int and r["gap"]>=0]
    bridge=dict(on_continuations=len(warm),gap_samples=len(gap),gap_zero=gap.count(0),
                gap_median_ms=stats.median(gap) if gap else None,
                fields={k:group([x for x in comparable if bridge_fields(x["lb"])==k])
                        for k in ("both","one","neither")})
    return dict(status="partial" if incomplete else "complete",rows=len(rows),sessions=len({x["session"] for x in rows}),
        matched=len(matched),match_counts=reasons,usage_compared=len(valid_m),usage_mismatches=diffs,
        accounts_seen=len({r["a"] for r in logs if r["a"] is not None}),
        sessions_with_multiple_accounts=sum(len(v)>1 for v in accounts.values()),
        transport=dict(collections.Counter(trans(r) for r in logs)),unknown_predecessors=missing_previous,
        bridge_signals=bridge,client_losses90=breaks,client_continuation_cached_pct=round(100*n("cached_tokens")/n("input_tokens"),2) if n("input_tokens") else None,
        client_by_account_transition={k:group(xs) for k,xs in pairs.items()},
        client_by_upstream_transport={k:group([y for y in comparable if trans(y["lb"])==k])
                                      for k in ("websocket","http","unknown")},
        lb_total_ms=times(logs,"ms"),lb_first_token_ms=times(logs,"ttft"))

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    g=parser.add_mutually_exclusive_group(required=True)
    g.add_argument("--check",action="store_true")
    g.add_argument("--validate",type=Path)
    g.add_argument("--input",type=Path)
    args=parser.parse_args()
    if args.check:
        d=docker_local()
        for lite in [True,False]:query(d,lite,0,0,True)
        return {"status":"schema_ok","queries":"read_only"}
    rows=read_client(args.validate or args.input)
    if args.validate:
        return {"status":"csv_ok","rows":len(rows),"sessions":len(set(x["session"] for x in rows))}
    lo=min(r["at"] for r in rows)-120
    hi=max(r["at"]+r["total_ms"]/1000 for r in rows)+121
    d=docker_local()
    return summary(rows,query(d,True,lo,hi),query(d,False,lo,hi))

if __name__=="__main__":
    try:
        result=main()
        print(json.dumps(result,indent=2,sort_keys=True))
        sys.exit(2 if result["status"]=="partial" or result.get("usage_mismatches") else 0)
    except AuditError as exc:
        print(json.dumps({"status":"error","reason":str(exc)}))
        sys.exit(1)
    except Exception:
        print('{"status":"error","reason":"input_or_schema_error"}')
        sys.exit(1)
