"""Apply the reviewed 2026-12-08 fixes, matching exact old content. No VK/API calls."""
import json,sys
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from pulkovo.config import Config
from pulkovo.db import Database
from pulkovo.knowledge_repairs import apply_repairs
if __name__=='__main__':
    db=Database(Config.load().database_url)
    results=apply_repairs(db,json.loads((ROOT/'deploy/knowledge-repairs-20261208.json').read_text()))
    print(json.dumps(results,ensure_ascii=False))
    if any(status not in ('updated','already_applied') for _,status in results):
        raise SystemExit('Some cards differ from the reviewed content; inspect them manually.')
