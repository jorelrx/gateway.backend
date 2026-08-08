"""
GATEWAY CENTRAL — fonte de verdade unica de todos os canais.

Canal-independente: dashboard, Telegram, app estilo Jira, o Dev (Claude Code)
e o Hermes (backmind) TODOS falam com este servidor. Nenhum estado vive no canal.

Endpoints principais:
  GET  /api/projects            -> lista projetos
  POST /api/projects            -> cria projeto  {name, folder?, objective?}
  GET  /api/projects/{id}/tickets
  POST /api/tickets             -> cria ticket   {project_id, title, type?, ...}
  POST /api/tickets/{id}/move   -> move status   {status, channel?}
  POST /api/tickets/{id}/comments -> comenta    {author, text}
  GET  /api/tickets/{id}/comments
  GET  /api/dev/state           -> estado do Dev
  POST /api/dev/state           -> atualiza estado (usado internamente)
  GET  /api/memory              -> memoria conectada
  POST /api/memory              -> cria memoria  {type, title, body?, tags?}
  GET  /api/history             -> historico recente

  POST /hook                    -> recebe hooks do Claude Code (PreToolUse etc.) -> atualiza dev_state
  GET  /status                  -> estado resumido do Dev (JSON)

O front (Next.js em Gateway.web) consome estas rotas. Rode o backend:
  uvicorn main:app --host 127.0.0.1 --port 8787
"""

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware

try:
    from winotify import Notification
except Exception:  # pragma: no cover
    Notification = None

from fastapi.staticfiles import StaticFiles

import models as db

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("gateway")

app = FastAPI(title="Gateway Central — Dev & Projetos")

# CORS: o front (Next.js em Gateway.web, porta 3000) consome a API de outra origem.
# IMPORTANTE: nao combine "*" com allow_credentials=True (browser rejeita). Listamos
# explicitamente as origens locais que usamos.
FRONT_ORIGINS = ["http://127.0.0.1:3000", "http://localhost:3000"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=FRONT_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

IDLE_TIMEOUT_SECONDS = 90
DEV_FOLDER = Path(r"C:\dev")
STATUSES = db.TICKET_STATUS
STATUS_LABELS = {
    "backlog": "Backlog", "aprovado": "Aprovado", "em_dev": "Em Dev",
    "review": "Review", "done": "Done",
}
STATUS_COLORS = {
    "backlog": "#6b7280", "aprovado": "#16a34a", "em_dev": "#2563eb",
    "review": "#d97706", "done": "#16a34a",
}
TYPE_COLORS = {
    "feature": "#2563eb", "bug": "#dc2626", "melhoria": "#a855f7",
    "duvida": "#0891b2", "tech-debt": "#ca8a04",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
async def parse_json(request: Request) -> dict:
    """JSON tolerante a encoding (alguns canais mandam latin-1/cp1252)."""
    raw = await request.body()
    for enc in ("utf-8", "latin-1", "cp1252"):
        try:
            return json.loads(raw.decode(enc))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
    # última tentativa: substitui bytes inválidos
    return json.loads(raw.decode("utf-8", "replace"))
def _project_from_cwd(cwd: str | None) -> int | None:
    if not cwd:
        return None
    name = cwd.rstrip("/\\").split("/")[-1].split("\\")[-1]
    for p in db.list_projects():
        if p["name"] == name or (p["folder"] or "").endswith(name):
            return p["id"]
    return None


def _is_activity(event_name: str) -> bool:
    return event_name in ("PreToolUse", "PostToolUse", "UserPromptSubmit", "PermissionRequest")


# ---------------------------------------------------------------------------
# API — Projects
# ---------------------------------------------------------------------------
@app.get("/api/projects")
def api_projects():
    return db.list_projects()


@app.get("/api/projects/summary")
def api_projects_summary():
    """Visao mestre: cada projeto + contagem de tickets por status + tem_git."""
    from pathlib import Path as _P
    out = []
    for p in db.list_projects():
        tickets = db.list_tickets(project_id=p["id"])
        by_status = {s: 0 for s in db.TICKET_STATUS}
        for t in tickets:
            by_status[t["status"]] = by_status.get(t["status"], 0) + 1
        folder = p.get("folder") or ""
        has_git = bool(folder) and _P(folder).joinpath(".git").exists()
        out.append({**p, "total_tickets": len(tickets), "by_status": by_status, "has_git": has_git})
    return out


@app.post("/api/projects")
async def api_create_project(request: Request):
    data = await parse_json(request)
    name = data.get("name")
    if not name:
        return JSONResponse({"error": "name obrigatorio"}, status_code=400)
    try:
        p = db.create_project(name, data.get("folder", ""), data.get("objective", ""),
                               data.get("status", "active"))
        return p
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@app.get("/api/projects/{pid}/tickets")
def api_project_tickets(pid: int):
    return db.list_tickets(project_id=pid)


@app.post("/api/scan/{pid}")
async def api_scan_project(pid: int, request: Request):
    """Varredura proativa do Dev: detecta stack e gera tickets de melhoria.
    Autonomia: cria tickets (backlog) em qualquer projeto; so executa sem
    aprovacao so no projeto Gateway. Aplica a regra vigente."""
    data = await parse_json(request)
    project = db.get_project(pid)
    if not project:
        return JSONResponse({"error": "projeto nao encontrado"}, status_code=404)
    folder = project.get("folder") or ""
    from pathlib import Path as _P
    root = _P(folder) if folder else None
    suggestions = []
    if root and root.exists():
        names = {p.name.lower() for p in root.iterdir()}
        files = [p for p in root.iterdir() if p.is_file()]

        # ---- detecta stack ----
        stack = []
        if "package.json" in names: stack.append("Node/JS")
        if any(n in names for n in ("requirements.txt", "pyproject.toml", "setup.py")): stack.append("Python")
        if any(n.endswith(".csproj") or n.endswith(".sln") for n in names): stack.append("C#/.NET")
        if "pom.xml" in names or "build.gradle" in names: stack.append("Java")
        if "cargo.toml" in names: stack.append("Rust")
        if "go.mod" in names: stack.append("Go")

        # ---- heuristicas de melhoria ----
        def add(title, body, prio=2, htype="melhoria"):
            suggestions.append({"title": title, "body": body, "type": htype, "priority": prio})

        if "readme.md" not in names and "readme" not in names:
            add("Adicionar README com visao geral e como rodar",
                f"Projeto {project['name']} sem README. Documentar objetivo, stack ({', '.join(stack) or 'desconhecida'}), setup e uso.", 3)
        if ".gitignore" not in names:
            add("Adicionar .gitignore", "Evitar commit de artefatos (node_modules, __pycache__, .env, dist).", 3)
        if not any(n in names for n in ("test", "tests", "spec", "__tests__")):
            add("Criar suite de testes", "Projeto sem pasta de testes detectada. Adicionar testes de regressao.", 2)
        if not any(n in names for n in (".github", ".gitlab-ci.yml", "ci.yml", "azure-pipelines.yml")):
            add("Configurar CI (pipeline de build/test)", "Sem pipeline de integracao continua detectado.", 2)
        if "license" not in names and "license.md" not in names:
            add("Definir LICENSE", "Projeto sem licenca explicita.", 3)
        if "dockerfile" not in names and "docker-compose.yml" not in names and stack:
            add("Containerizar a aplicacao (Dockerfile)", f"Facilitar deploy/ambiente. Stack: {', '.join(stack)}.", 2)
        if "package.json" in names and "package-lock.json" not in names and "yarn.lock" not in names:
            add("Travar dependencias (lockfile)", "package.json sem lockfile — builds nao reproduziveis.", 2)
        if not stack:
            add("Identificar/contribuir stack do projeto", "Nao foi possivel detectar stack automaticamente. Revisar estrutura de pastas.", 3)
    else:
        add("Apontar/corrigir caminho da pasta do projeto",
            f"Pasta informada nao existe: '{folder}'. Verificar em settings do projeto.", 1, "bug")

    # cria os tickets (backlog, criado pelo Dev — sugestao pro dono revisar)
    # dedup: nao recria melhoria ja existente no projeto (backlog/aprovado/em_dev)
    existing_titles = {t["title"] for t in db.list_tickets(project_id=pid)
                       if t["status"] in ("backlog", "aprovado", "em_dev")}
    created = []
    skipped = 0
    for s in suggestions:
        if s["title"] in existing_titles:
            skipped += 1
            continue
        t = db.create_ticket(
            project_id=pid, title=s["title"], body=s["body"],
            type=s["type"], status="backlog", priority=s["priority"], created_by="dev",
        )
        created.append(t)

    # log de rastreabilidade
    db.add_dev_log(
        event="ScanMelhorias", kind="status", verb="varreu",
        detail=f"varreu {project['name']} -> {len(created)} melhorias (skip {skipped})",
        tool="scan", target=folder, project_id=pid,
    )
    return {"project": project["name"], "stack": stack if root and root.exists() else [],
            "suggestions": len(created), "skipped": skipped,
            "tickets": [t["code"] for t in created]}


@app.get("/api/tickets")
def api_all_tickets():
    return db.list_tickets()


@app.get("/api/tickets/{tid}")
def api_get_ticket(tid: int):
    t = db.get_ticket(tid)
    if not t:
        return JSONResponse({"error": "not found"}, status_code=404)
    return t


# ---------------------------------------------------------------------------
# API — Tickets
# ---------------------------------------------------------------------------
@app.post("/api/tickets")
async def api_create_ticket(request: Request):
    data = await parse_json(request)
    pid = data.get("project_id")
    title = data.get("title")
    if not pid or not title:
        return JSONResponse({"error": "project_id e title obrigatorios"}, status_code=400)
    t = db.create_ticket(
        project_id=int(pid), title=title, body=data.get("body", ""),
        type=data.get("type", "feature"), status=data.get("status", "backlog"),
        priority=int(data.get("priority", 2)), created_by=data.get("created_by", "owner"),
    )
    return t


@app.post("/api/tickets/{tid}/move")
async def api_move_ticket(tid: int, request: Request):
    data = await parse_json(request)
    status = data.get("status")
    channel = data.get("channel", "api")
    if status not in STATUSES:
        return JSONResponse({"error": f"status deve ser um de {STATUSES}"}, status_code=400)
    try:
        t = db.move_ticket(tid, status, channel)
        return t or JSONResponse({"error": "ticket nao encontrado"}, status_code=404)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@app.post("/api/tickets/bulk-move")
async def api_bulk_move_tickets(request: Request):
    data = await parse_json(request)
    ids = data.get("ids", [])
    status = data.get("status")
    channel = data.get("channel", "web")
    if not ids or not status:
        return JSONResponse({"error": "ids e status obrigatorios"}, status_code=400)
    if status not in STATUSES:
        return JSONResponse({"error": f"status deve ser um de {STATUSES}"}, status_code=400)
    try:
        moved = db.move_tickets_bulk([int(i) for i in ids], status, channel)
        return {"moved": moved, "status": status}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@app.get("/api/tickets/{tid}/comments")
def api_ticket_comments(tid: int):
    return db.list_comments(tid)


# ---------------------------------------------------------------------------
# API — Roles (funções do Dev) + Foco
# ---------------------------------------------------------------------------
@app.get("/api/roles")
def api_roles():
    db.seed_roles()
    return db.list_roles()


@app.get("/api/dev/focus")
def api_get_focus():
    db.seed_roles()
    return db.get_dev_focus()


@app.post("/api/dev/focus")
async def api_set_focus(request: Request):
    data = await parse_json(request)
    focus = db.set_dev_focus(
        project_id=data.get("project_id"),
        ticket_id=data.get("ticket_id"),
        role_key=data.get("role_key"),
        set_by=data.get("set_by", "owner"),
    )
    return focus


@app.post("/api/tickets/{tid}/comments")
async def api_add_comment(tid: int, request: Request):
    data = await parse_json(request)
    author = data.get("author", "owner")
    text = data.get("text", "").strip()
    if not text:
        return JSONResponse({"error": "text obrigatorio"}, status_code=400)
    return db.add_comment(tid, author, text)


# ---------------------------------------------------------------------------
# API — Dev state
# ---------------------------------------------------------------------------
@app.get("/api/dev/state")
def api_dev_state():
    return db.get_dev_state()


@app.post("/api/dev/state")
async def api_set_dev_state(request: Request):
    data = await parse_json(request)
    return db.update_dev_state(
        working=bool(data.get("working", False)),
        project_id=data.get("project_id"),
        ticket_id=data.get("ticket_id"),
        last_event=data.get("last_event", ""),
        session_id=data.get("session_id", ""),
    )


# ---------------------------------------------------------------------------
# API — Memory (canal-independente)
# ---------------------------------------------------------------------------
@app.get("/api/memory")
def api_memory(type: str | None = None):
    return db.list_memory(type)


@app.post("/api/memory")
async def api_create_memory(request: Request):
    data = await parse_json(request)
    title = data.get("title")
    if not title:
        return JSONResponse({"error": "title obrigatorio"}, status_code=400)
    return db.create_memory(
        type=data.get("type", "note"), title=title, body=data.get("body", ""),
        tags=data.get("tags", ""), created_by=data.get("created_by", "owner"),
    )


@app.get("/api/history")
def api_history(limit: int = 30):
    return db.recent_history(limit)


# ---------------------------------------------------------------------------
# Hooks do Dev (Claude Code) -> rastreabilidade + estado
# ---------------------------------------------------------------------------
def _parse_hook_log(name: str, payload: dict) -> dict | None:
    """Transforma o payload do Claude Code num registro de log legivel.
    Retorna dict(kind, verb, detail, tool, target) ou None se nao aplicavel."""
    tool = (payload.get("tool_name") or "").strip()
    tinput = payload.get("tool_input") or {}
    session = (payload.get("session_id") or "")[:8]

    # Prompt do usuario (UserPromptSubmit)
    if name == "UserPromptSubmit":
        txt = ""
        msg = payload.get("message") or {}
        if isinstance(msg, dict):
            txt = (msg.get("content") or "")
            if isinstance(txt, list):  # conteudo estruturado
                txt = " ".join(c.get("text", "") for c in txt if isinstance(c, dict))
        return {"kind": "prompt", "verb": "perguntou", "detail": (txt or "")[:300],
                "tool": "prompt", "target": "", "session_id": session}

    if name == "Stop":
        return {"kind": "status", "verb": "parou", "detail": "Dev encerrou a sessao",
                "tool": "stop", "target": "", "session_id": session}

    if name == "Notification":
        return {"kind": "status", "verb": "notificou", "detail": str(payload.get("message", ""))[:200],
                "tool": "notification", "target": "", "session_id": session}

    # Ferramentas (PreToolUse / PostToolUse)
    if tool:
        target = ""
        verb = "usou"
        if tool == "Bash":
            target = (tinput.get("command") or "").strip()
            verb = "executou"
        elif tool in ("Write", "Edit", "MultiEdit"):
            target = tinput.get("file_path") or ""
            verb = "criou" if tool == "Write" else "alterou"
        elif tool in ("Read", "Grep", "Glob", "View"):
            target = tinput.get("file_path") or tinput.get("pattern") or tinput.get("path") or ""
            verb = "leu" if tool in ("Read", "View") else "procurou"
        elif tool == "TodoWrite":
            verb = "atualizou tarefas"
        elif tool in ("WebFetch", "WebSearch"):
            target = tinput.get("url") or tinput.get("query") or ""
            verb = "acessou web"
        else:
            # qualquer outra ferramenta: pega o primeiro argumento nao-vazio
            for k in ("file_path", "path", "command", "prompt", "query", "url"):
                if tinput.get(k):
                    target = str(tinput[k])[:200]; break
        detail = f"{tool}: {target}" if target else tool
        return {"kind": "tool", "verb": verb, "detail": detail[:300],
                "tool": tool, "target": target[:300], "session_id": session}
    return None


@app.post("/hook")
async def receive_hook(request: Request):
    try:
        payload = await parse_json(request)
    except Exception:
        payload = {"raw": (await request.body()).decode(errors="replace")}

    name = payload.get("hook_event_name", "?")
    cwd = payload.get("cwd")
    pid = _project_from_cwd(cwd) if _is_activity(name) else None

    if _is_activity(name):
        # session_id COMPLETO no dev_state (precisamos do UUID inteiro para
        # localizar o transcript do Claude Code). So truncamos para 8 no dev_log.
        db.update_dev_state(
            working=True, project_id=pid, last_event=name,
            session_id=(payload.get("session_id") or "").strip(),
        )

    if name == "Stop":
        # ao parar, marca ocioso mas mantem projeto/ticket para contexto
        st = db.get_dev_state()
        db.update_dev_state(working=False, project_id=st.get("project_id"),
                            ticket_id=st.get("ticket_id"))

    # rastreabilidade: registra tudo que o Dev faz (sem excecao)
    log_entry = _parse_hook_log(name, payload)
    if log_entry:
        db.add_dev_log(
            event=name, kind=log_entry["kind"], verb=log_entry["verb"],
            detail=log_entry["detail"], tool=log_entry["tool"],
            target=log_entry["target"], project_id=pid,
            session_id=log_entry.get("session_id", ""),
        )

    db.log_history("dev", None, name, "dev", f"{name} project={pid}")
    log.info("hook %s project=%s", name, pid)

    # ---- captura do "pensando e respondendo" do Dev ----
    # O Claude Code nao manda o texto da resposta no hook; lemos o transcript da
    # sessao (JSONL) e gravamos a ultima resposta completa como dev_log (kind=answer).
    # Disparado em PostToolUse/Stop, quando ja existe resposta escrita no transcript.
    if name in ("PostToolUse", "Stop"):
        sid = (payload.get("session_id") or "").strip()
        if sid:
            try:
                ans = db.extract_session_answer(sid, cwd)
                if ans and ans.get("text"):
                    detail = ans["text"]
                    db.add_dev_log(
                        event="DevAnswer", kind="answer", verb="respondeu",
                        detail=detail[:4000], tool="assistant",
                        target=ans.get("at", ""), project_id=pid,
                        session_id=sid[:8],
                    )
                    if ans.get("thinking"):
                        db.add_dev_log(
                            event="DevThinking", kind="think", verb="pensou",
                            detail=ans["thinking"][:4000], tool="thinking",
                            target=ans.get("at", ""), project_id=pid,
                            session_id=sid[:8],
                        )
            except Exception as e:
                log.warning("falha ao capturar resposta da sessao %s: %s", sid, e)

    # toast opcional
    if Notification and name in ("Stop", "Notification"):
        try:
            Notification(app_id="Dev", title=f"Dev: {name}",
                         msg=f"projeto {pid}", duration="short").show()
        except Exception:
            pass

    return {"ok": True}


@app.get("/api/dev/answer")
def api_dev_answer(session_id: str | None = None, cwd: str | None = None,
                   limit: int = 5):
    """Retorna as ultimas N respostas/textos do Dev a partir do transcript.

    Se session_id nao vier, usa o session_id do dev_state (se houver).
    Usado pelo painel 'Resposta do Dev' no front.
    """
    if not session_id:
        st = db.get_dev_state()
        session_id = (st.get("session_id") or "").strip() or None
    if not session_id:
        return []
    path = db.find_session_transcript(session_id, cwd)
    if not path:
        return []
    out = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    o = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                if o.get("type") != "assistant":
                    continue
                msg = o.get("message") or {}
                if msg.get("role") != "assistant":
                    continue
                content = msg.get("content")
                if not isinstance(content, list):
                    continue
                t_acc = ""; k_acc = ""
                for blk in content:
                    if not isinstance(blk, dict):
                        continue
                    if blk.get("type") == "text" and blk.get("text"):
                        t_acc += blk["text"]
                    elif blk.get("type") == "thinking" and blk.get("thinking"):
                        k_acc += blk["thinking"]
                if t_acc.strip() or k_acc.strip():
                    out.append({
                        "text": t_acc.strip(), "thinking": k_acc.strip(),
                        "at": o.get("timestamp", ""), "session_id": session_id,
                    })
    except OSError:
        return []
    return out[-limit:]


@app.get("/api/dev/log")
def api_dev_log(limit: int = 200, project_id: int | None = None):
    rows = db.recent_dev_log(limit)
    if project_id is not None:
        rows = [r for r in rows if r.get("project_id") == project_id]
    return rows


@app.get("/api/dev/log/stream")
async def api_dev_log_stream(project_id: int | None = None):
    """SSE: envia so as NOVAS linhas do dev_log (push real, sem polling).
    Envia um snapshot inicial (ultimas 150) e depois fica em loop long-poll de 2s
    entregando o que aparecer. Cliente reconecta sozinho pelo protocolo SSE."""
    from fastapi.responses import StreamingResponse
    import asyncio

    async def event_gen():
        # snapshot inicial (mais recentes primeiro, como o DevLog espera)
        initial = db.recent_dev_log(150)
        if project_id is not None:
            initial = [r for r in initial if r.get("project_id") == project_id]
        if initial:
            yield f"event: snapshot\ndata: {json.dumps(initial, default=str)}\n\n"
        last_id = db.latest_dev_log_id()
        try:
            while True:
                await asyncio.sleep(2)
                novos = db.dev_log_after(last_id)
                if project_id is not None:
                    novos = [r for r in novos if r.get("project_id") == project_id]
                for r in novos:
                    last_id = r["id"]
                    yield f"event: line\ndata: {json.dumps(r, default=str)}\n\n"
        except asyncio.CancelledError:
            return
    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )



@app.get("/status")
def status():
    st = db.get_dev_state()
    now = datetime.now(timezone.utc)
    working = False
    idle_for = None
    if st.get("last_activity_at"):
        delta = (now - datetime.fromisoformat(st["last_activity_at"])).total_seconds()
        idle_for = int(delta)
        working = bool(st.get("working")) and delta < IDLE_TIMEOUT_SECONDS
    project = None
    if st.get("project_id"):
        p = db.get_project(st["project_id"])
        project = p["name"] if p else None
    db.seed_roles()
    focus = db.get_dev_focus()
    return {
        "working": working, "idle_seconds": idle_for,
        "project": project, "last_event": st.get("last_event"),
        "updated_at": now.isoformat(),
        "focus": {
            "project_id": focus.get("project_id"),
            "project_name": focus.get("project_name"),
            "ticket_id": focus.get("ticket_id"),
            "ticket_code": focus.get("ticket_code"),
            "role_key": focus.get("role_key"),
            "role_label": focus.get("role_label"),
        },
    }


# ---------------------------------------------------------------------------
# API-only: o front (Next.js em Gateway.web) consome estas rotas.
# A antiga rota /dash (HTML puro) foi removida na migração para Next.js.
# ---------------------------------------------------------------------------


if __name__ == "__main__":
    db.init_db()
    log.info("Gateway DB pronto")
