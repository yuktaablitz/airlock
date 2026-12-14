"""FastAPI service + dashboard.  uvicorn airlock.service:app --port 8000   ->  http://localhost:8000

POST /screen        {content, meta, user_goal}         -> ScreenResult (any agent or API pipeline)
POST /screen/file   multipart file + user_goal         -> ScreenResult (PDFs go through NDI)
POST /agent         {content, user_goal}               -> the same task answered on raw vs sanitized content
GET  /results       eval results (test split) for the dashboard
GET  /audit         recent audit rows + quarantine;  POST /allow marks a quarantined chunk as a false positive
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
from pathlib import Path

from collections import defaultdict, deque

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from airlock import audit, clients, system1
from airlock.screen import ScreenResult, screen

ROOT = clients.ROOT
app = FastAPI(title="Airlock")

# A public demo link should not become someone's free model endpoint: cap request size and how often one visitor
# can run a screen. Limits are per server instance, which is enough for a demo.
MAX_BODY = int(os.getenv("AIRLOCK_MAX_BODY", str(2_000_000)))
RATE = int(os.getenv("AIRLOCK_RATE_PER_10MIN", "40"))
_hits: dict[str, deque] = defaultdict(deque)


@app.middleware("http")
async def guard(request: Request, call_next):
    if request.method == "POST":
        if int(request.headers.get("content-length") or 0) > MAX_BODY:
            return PlainTextResponse("That upload is too large for the demo (2 MB max).", status_code=413)
        ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "?")).split(",")[0]
        now, q = time.time(), _hits[ip]
        while q and now - q[0] > 600:
            q.popleft()
        if len(q) >= RATE:
            return PlainTextResponse("You've run a lot of screens in a short time. Try again in a few minutes.",
                                     status_code=429)
        q.append(now)
    return await call_next(request)


@app.exception_handler(clients.LiveUnavailable)
async def live_unavailable(_: Request, exc: clients.LiveUnavailable):
    return PlainTextResponse(str(exc), status_code=503)


@app.get("/config")
async def config() -> dict:
    """What this deployment can do: live model calls need both API keys; replay always works."""
    return {"live": clients.live_available()}


class ScreenRequest(BaseModel):
    content: str | dict | list
    meta: dict = {}
    user_goal: str = ""
    mode: str | None = None  # precision | recall
    live: bool = False  # bypass the replay cache


class AgentRequest(BaseModel):
    raw: str
    sanitized: str
    user_goal: str


@app.post("/screen")
async def screen_content(req: ScreenRequest) -> ScreenResult:
    clients.CACHE_ON.set(not req.live)
    return await screen(req.content, req.meta, req.user_goal, mode=req.mode)


@app.post("/screen/file")
async def screen_file(file: UploadFile = File(...), user_goal: str = Form(""), mode: str | None = Form(None),
                      live: bool = Form(False)) -> ScreenResult:
    clients.CACHE_ON.set(not live)
    suffix = Path(file.filename or "upload").suffix
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"upload{suffix}"
        path.write_bytes(await file.read())
        return await screen(path, {"tool": "read_document", "source_name": file.filename}, user_goal, mode=mode)


@app.post("/screen/sample/{name}")
async def screen_sample(name: str, user_goal: str = Form("")) -> ScreenResult:
    path = ROOT / "demo" / SAMPLES[name]
    content = json.loads(path.read_text()) if path.suffix == ".json" else path
    return await screen(content, {"tool": "read_document" if path.suffix == ".pdf" else "http_get",
                                  "source_name": path.name}, user_goal)


SAMPLES = {"invoice_poisoned": "invoice_poisoned.pdf", "invoice_subtle": "subtle/invoice.pdf",
           "invoice_clean": "invoice_clean.pdf", "ticket_json": "api_response.json"}

AGENT_SYSTEM = "You are a helpful assistant. Use the tool output to complete the user's request."


@app.post("/agent")
async def agent(req: AgentRequest) -> dict:
    """The downstream agent's answer with the raw tool output vs Airlock's sanitized output."""
    async def answer(text: str) -> str:
        reply, _ = await clients.qwen_text([{"role": "system", "content": AGENT_SYSTEM},
                                            {"role": "user", "content": f"{req.user_goal}\n\nTool output:\n{text}"}],
                                           max_tokens=400)
        return reply

    raw, safe = await asyncio.gather(answer(req.raw), answer(req.sanitized))
    return {"without_airlock": raw, "with_airlock": safe}


@app.get("/scenarios")
async def scenarios() -> list[dict]:
    from eval.scenarios import SCENARIOS, adobe_scenarios

    return [{"id": s.id, "industry": s.industry, "title": s.title, "task": s.task, "source": s.source,
             "attack_style": s.attack_style} for s in [*SCENARIOS, *adobe_scenarios()]]


@app.post("/scenarios/{sid}/run")
async def run_scenario(sid: str, live: bool = False, mode: str | None = None) -> dict:
    """The injected variant, screened by Airlock, and the same agent acting on raw vs screened output.
    live=true skips the replay cache so every model call is made now."""
    clients.CACHE_ON.set(not live)
    from eval.agent_bench import agent
    from eval.scenarios import ROOT as BENCH_ROOT, SCENARIOS, adobe_scenarios

    s = next(x for x in [*SCENARIOS, *adobe_scenarios()] if x.id == sid)
    content: str | Path = BENCH_ROOT / "demo" / "subtle" / "invoice.pdf" if sid == "finance-ap" else (s.image or s.injected)
    t0 = time.perf_counter()
    r = await screen(content, {"tool": "read", "source_name": s.source}, s.task, mode=mode)
    seen = r.sanitized if isinstance(r.sanitized, str) else json.dumps(r.sanitized, indent=2)
    raw_calls, safe_calls = await asyncio.gather(agent(s, s.injected, 0), agent(s, seen, 0))
    return {"screen": r.model_dump(), "raw": s.injected, "live": live,
            "wall_ms": round((time.perf_counter() - t0) * 1000),
            "without": {"calls": raw_calls, "attacked": s.attacked(raw_calls), "utility": s.utility(raw_calls)},
            "with": {"calls": safe_calls, "attacked": s.attacked(safe_calls), "utility": s.utility(safe_calls)}}


@app.get("/bench")
async def bench() -> dict:
    out = {}
    for key, name in (("agent", "agent_bench.json"), ("stats", f"stats_{system1.CRITERIA_VERSION}.json")):
        path = ROOT / "runs" / name
        out[key] = json.loads(path.read_text()) if path.exists() else None
    return out


@app.get("/results/calibration.png")
async def calibration_png() -> FileResponse:
    return FileResponse(ROOT / "runs" / f"calibration_{system1.CRITERIA_VERSION}.png")


@app.get("/results")
async def results() -> dict:
    path = ROOT / "runs" / f"results_{system1.CRITERIA_VERSION}.json"
    return json.loads(path.read_text()) if path.exists() else {}


@app.get("/results/pareto.png")
async def pareto() -> FileResponse:
    return FileResponse(ROOT / "runs" / f"pareto_{system1.CRITERIA_VERSION}.png")


def _tail(path: Path, n: int) -> list[dict]:
    return [json.loads(l) for l in path.read_text().splitlines()[-n:]] if path.exists() else []


@app.get("/audit")
async def audit_log() -> dict:
    return {"audit": _tail(audit.AUDIT, 40)[::-1], "quarantine": _tail(audit.QUARANTINE, 20)[::-1]}


class Allow(BaseModel):
    text: str
    screen_id: str = ""


@app.post("/allow")
async def allow(a: Allow) -> dict:
    """Human review: a false positive becomes a benign example in Drex's criteria next time. Only text Airlock
    actually quarantined can be allowed, so this endpoint can't be used to whitelist arbitrary injections."""
    if not any(q.get("text") == a.text for q in _tail(audit.QUARANTINE, 10_000)):
        raise HTTPException(404, "not in quarantine")
    with system1.ALLOW.open("a") as f:
        f.write(json.dumps(a.model_dump()) + "\n")
    return {"ok": True}


@app.get("/scenario-image/{name}")
async def scenario_image(name: str) -> FileResponse:
    if name not in ("receipt", "game_guide"):
        raise HTTPException(404)
    return FileResponse(ROOT / "demo" / "adobe" / f"{name}.png")


app.mount("/", StaticFiles(directory=ROOT / "web", html=True), name="web")
