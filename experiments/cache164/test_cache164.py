import base64
import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import cache164 as a

def wrap(r):
    msg="litellm:custom_llm_provider:openai;model_id:test;response_id:"+r
    return "resp_"+base64.b64encode(msg.encode()).decode()

class Tests(unittest.TestCase):
    def setUp(self):
        self.data=[]
        self.spend=[]
        self.lb=[]
        for j in range(4):
            r="resp_PRIVATE"+str(j)
            self.data.append(dict(session="PRIVATE",turn=j+1,litellm_call_id="PRIVATE"+str(j),response_id=wrap(wrap(r)),
                               input_tokens=10000,cached_tokens=9900 if j in [1,3] else 0))
            self.spend.append(dict(call_id="PRIVATE"+str(j),rid=wrap(r)))
            self.lb.append(dict(rid=r,st="success",tr="http",a=1+j//2,i=10000,c=self.data[-1]['cached_tokens'],ttft=501,ms=901))
    def report(self):
        out=a.summary(self.data,self.spend,self.lb)
        self.assertNotIn('PRIVATE',json.dumps(out))
        return out
    def test_join(self):
        r=self.report()
        self.assertEqual((r['matched'],r['client_losses90'],r['usage_mismatches']),(4,1,0))
        self.assertEqual(r['status'],'complete')
        self.assertEqual(r["client_by_account_transition"]["changed"]["zero"],1)
        self.assertEqual(r["client_by_account_transition"]["same"]["hits95"],2)
    def test_bridge_presence(self):
        self.lb[0].update(queue=0,gap=0)
        self.lb[1].update(queue=0,gap=8000)
        self.lb[2].update(queue=None,gap=0)
        self.lb[3].update(queue=None,gap=None)
        b=self.report()["bridge_signals"]
        self.assertEqual([b["fields"][k]["pairs"] for k in ("both","one","neither")],[1,1,1])
        self.assertEqual((b["gap_samples"],b["gap_zero"],b["gap_median_ms"]),(2,1,4000))
    def test_bridge_missing(self):
        self.lb[1]["st"]="failed"
        b=self.report()["bridge_signals"]
        self.assertEqual(b["fields"]["neither"]["pairs"],2)
        self.assertEqual(b["on_continuations"],2)
        self.assertIsNone(b["gap_median_ms"])
    def test_opaque(self):
        for i,x in enumerate(self.data):
            x["response_id"]="resp_OPAQUE"+str(i)
        self.assertEqual(self.report()["matched"],4)
    def test_direct(self):
        self.spend=[]
        self.assertEqual(self.report()["match_counts"],{"by_response_only":4})
    def test_no_guess(self):
        self.lb[1]["rid"]="resp_OTHER"
        r=self.report()
        self.assertEqual((r["status"],r["matched"],r["client_by_account_transition"]["unknown"]["pairs"]),("partial",3,2))
    def test_one_to_one(self):
        self.lb.append(self.lb[0].copy())
        self.assertEqual(self.report()["match_counts"]["ambiguous"],1)
    def test_inconsistent(self):
        self.data[0]["response_id"]=self.data[1]["response_id"]
        self.assertEqual(self.report()["matched"],2)
    def test_spend_ambiguous(self):
        self.spend.append(self.spend[1].copy())
        self.assertEqual(self.report()["matched"],3)
    def test_no_account(self):
        self.lb[1]['a']=None
        self.assertEqual(self.report()["client_by_account_transition"]["unknown"]["pairs"],2)
    def test_changed_usage(self):
        self.lb[1]["c"]=0
        self.assertEqual(self.report()["usage_mismatches"],1)
    def test_unavailable(self):
        self.lb[1]["c"]=None
        self.lb[2]["tr"]="PRIVATE"
        self.lb[3]["st"]="failed"
        r=self.report()
        self.assertEqual((r["matched"],r["usage_compared"],r["transport"]["unknown"]),(3,2,1))
    def test_no_gap_inference(self):
        self.data.pop(1)
        r=self.report()
        self.assertEqual(r["unknown_predecessors"],1)
        self.assertEqual(r["client_by_account_transition"]["changed"]["pairs"],0)
    def test_csv(self):
        header="session;turn;response_id;litellm_call_id;input_tokens;cached_tokens;ts_utc;total_ms\n"
        sample="synthetic;1;resp_test;call;123;0;2026-01-01T00:00:00.000Z;1\n"
        with tempfile.TemporaryDirectory() as tmp:
            z=Path(tmp)/"test.zip"
            with zipfile.ZipFile(z,'w') as bundle:
                bundle.writestr("requests.csv",header+sample)
                bundle.writestr("other.txt","not read")
            self.assertEqual(len(a.read_client(z)),1)
            with zipfile.ZipFile(z,'a') as bundle:
                bundle.writestr("test/requests.csv",header+sample)
            with self.assertRaises(a.AuditError):a.read_client(z)
            p=Path(tmp)/"test.csv"
            p.write_text(header+sample*2)
            with self.assertRaises(a.AuditError):a.read_client(p)
    def test_readonly(self):
        with patch.object(a,'command',return_value=b'') as c:
            for lite in (True,False):
                a.query(['docker'],lite,0,1)
                _,sql=c.call_args.args
                self.assertIn(b'READ ONLY',sql)
                self.assertIn(b'ROLLBACK;',sql)
                self.assertNotIn(b'PRIVATE',sql)
    def test_local(self):
        with patch.dict(os.environ,{'DOCKER_HOST':'tcp://remote.invalid:2376','DOCKER_CONTEXT':''}):
            with self.assertRaises(a.AuditError):a.docker_local()
if __name__=="__main__":unittest.main()
