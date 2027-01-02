#!/usr/bin/env python3
"""Collect the 13 successful dev-task artifacts from run 53120197932.
Run inside GitHub Actions (GH_TOKEN available). No model/Adaption calls.
Extracts only entry/artifacts/<task>/ + results.json from each artifact zip,
merges manifest.json task entries, writes artifacts-summary.json.
"""
import json, os, pathlib, subprocess, sys, zipfile, shutil
RUN="53120197932"; REPO="gepewe1/yuga-ple-harness"
TASKS=["data-hall-mep-routing","data-hall-mep-routing-offset","data-center-site-model",
"roof-deck-design","wind-diaphragm-shear","seismic-diaphragm-shear",
"heat-rejection-life-cycle-cost","cooling-water-flush-plan","mv-conveyance-study",
"data-hall-device-takeoff","division-26-specifications","frame-extension-method",
"foundation-strategy"]  # lv-cable-sizing + eor-review-corrections excluded: judge unavailable, no artifacts exported
WAVE={**{t:"wave1" for t in TASKS[:3]},**{t:"wave2" for t in TASKS[3:12]},"foundation-strategy":"wave3"}
root=pathlib.Path.cwd(); entry=root if root.name=="entry" else root/"entry"; out=entry/"artifacts"; out.mkdir(parents=True,exist_ok=True)
tmp=root/"_collect"; tmp.mkdir(exist_ok=True)
def gh(*a): return subprocess.check_output(["gh","api",*a],text=True)
arts=json.loads(gh(f"repos/{REPO}/actions/runs/{RUN}/artifacts?per_page=100"))["artifacts"]
by_name={}
for a in arts: by_name.setdefault(a["name"],a)  # newest first
manifest=None; summary=[]
for t in TASKS:
    name=f"ple-{WAVE[t]}-{t}-artifacts"; a=by_name[name]
    zpath=tmp/f"{t}.zip"
    with open(zpath,"wb") as f: subprocess.run(["gh","api",f"repos/{REPO}/actions/artifacts/{a['id']}/zip"],stdout=f,check=True)
    z=zipfile.ZipFile(zpath)
    for n in z.namelist():
        if n.startswith(f"entry/artifacts/{t}/"):
            dest=out/n[len("entry/artifacts/"):]
            dest.parent.mkdir(parents=True,exist_ok=True)
            if not n.endswith("/"): dest.write_bytes(z.read(n))
        elif n.endswith("results.json") and "/runs/" in n:
            r=json.loads(z.read(n))
            for task in r.get("tasks",[]):
                if task.get("id")==t: summary.append({"task":t,"score":task.get("score"),"seconds":task.get("seconds"),"tokens":task.get("tokens"),"status":task.get("status")})
    m=json.loads(z.read("entry/artifacts/manifest.json"))
    if manifest is None: manifest=dict(m); manifest["tasks"]={}
    manifest["tasks"].update({t:m["tasks"][t]})
    print(t,"ok",a["size_in_bytes"])
(out/"manifest.json").write_text(json.dumps(manifest,indent=2)+"\n")
scores=[s["score"] for s in summary if isinstance(s.get("score"),(int,float))]
doc={"run":RUN,"tasks_run":len(summary),"dev_tasks_total":29,
 "mean_over_29":(sum(scores)/29 if scores else None),"mean_over_run":(sum(scores)/len(scores) if scores else None),
 "excluded_judge_unavailable":["lv-cable-sizing","eor-review-corrections"],"per_task":summary}
(entry/"artifacts-summary.json").write_text(json.dumps(doc,indent=2)+"\n")
print(json.dumps(doc,indent=2))
