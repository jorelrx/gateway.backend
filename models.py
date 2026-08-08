"""
Models - Fonte de verdade do Gateway (SQLite via sqlite3 stdlib).

Tudo que qualquer canal (dashboard, Telegram, app, Dev, Hermes) lê ou escreve
passa por aqui. O estado NUNCA vive no canal: o canal é apenas uma janela.

Tabelas:
  projects    - os projetos da "empresa"
  tickets     - cards kanban (feature/bug/melhoria/duvida/tech-debt)
  comments    - comentarios em tickets (Dono<->Dev, qualquer canal)
  history     - log de mudancas (audit trail canal-independente)
  dev_state   - estado continuo do Dev (trabalhando/ocioso, projeto, task)
  memory      - memoria conectada, canal-independente (type: note|decision|context|feedback)
"""

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DB_PATH = Path(__file__).parent / "gateway.db"

PROJECT_STATUSES = ["active", "paused", "archived"]
TICKET_TYPES = ["feature", "bug", "melhoria", "duvida", "tech-debt"]
# Colunas do Kanban (ordem importa)
TICKET_STATUS = ["backlog", "aprovado", "em_dev", "review", "done"]
DEV_STATUSES = ["idle", "working"]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# Lock de thread: serializa TODOS os acessos ao SQLite (uvicorn multi-thread).
# SQLite + Windows + WAL trava escritas concorrentes de conexoes diferentes;
# a solucao robusta e UMA conexao compartilhada, protegida por lock.
import threading as _threading
_db_lock = _threading.Lock()
_conn: "sqlite3.Connection | None" = None


def get_conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        _conn = sqlite3.connect(str(DB_PATH), timeout=60, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA foreign_keys = ON")
    return _conn


def with_conn(fn):
    """Executa fn(conn) sob lock global (serializa leitura+escrita)."""
    with _db_lock:
        return fn(get_conn())


def release_conn(conn: "sqlite3.Connection") -> None:
    """Comita se houver transacao pendente. NAO fecha a conexao singleton
    (ela e reusada entre threads). O close real so ocorre no shutdown."""
    try:
        conn.commit()
    except sqlite3.OperationalError:
        pass


def init_db() -> None:
    conn = get_conn()
    # WAL uma unica vez (escritas concorrentes nao travam leituras no Windows).
    try:
        conn.execute("PRAGMA journal_mode = WAL")
    except sqlite3.OperationalError:
        pass
    cur = conn.cursor()
    cur.executescript(
        """
        CREATE TABLE IF NOT EXISTS projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            folder TEXT,
            objective TEXT,
            status TEXT NOT NULL DEFAULT 'active',
            color TEXT DEFAULT '',
            icon TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS tickets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT,                       -- ex: PRJ-12 (curto, legivel)
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            title TEXT NOT NULL,
            body TEXT DEFAULT '',
            type TEXT NOT NULL DEFAULT 'feature',
            status TEXT NOT NULL DEFAULT 'backlog',
            priority INTEGER DEFAULT 2,      -- 1 alta, 2 media, 3 baixa
            assigned_to TEXT DEFAULT 'dev',  -- 'dev' | 'owner' | null
            created_by TEXT DEFAULT 'owner', -- 'owner' | 'dev' | 'hermes'
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_id INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
            author TEXT NOT NULL,            -- 'owner' | 'dev' | 'hermes' | 'channel:telegram' ...
            text TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            entity TEXT NOT NULL,            -- 'ticket' | 'project' | 'dev' | 'memory'
            entity_id INTEGER,
            action TEXT NOT NULL,            -- 'create' | 'move' | 'comment' | 'approve' | ...
            channel TEXT,                    -- 'dashboard' | 'telegram' | 'api' | 'dev' | 'hermes'
            detail TEXT,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS dev_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),  -- sempre 1 registro
            working INTEGER NOT NULL DEFAULT 0,
            project_id INTEGER,
            ticket_id INTEGER,
            last_event TEXT,
            last_activity_at TEXT,
            session_id TEXT,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS memory (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            type TEXT NOT NULL DEFAULT 'note',  -- note|decision|context|feedback
            title TEXT NOT NULL,
            body TEXT DEFAULT '',
            tags TEXT DEFAULT '',                -- separado por virgula
            created_by TEXT DEFAULT 'owner',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS roles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key TEXT NOT NULL UNIQUE,           -- 'implementador' | 'revisor' | ...
            label TEXT NOT NULL,               -- 'Implementador'
            description TEXT DEFAULT '',
            rules TEXT DEFAULT '',              -- regras de atuacao (markdown curto)
            focus_hint TEXT DEFAULT '',         -- que tipos de ticket ele prioriza
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS dev_focus (
            id INTEGER PRIMARY KEY CHECK (id = 1),  -- sempre 1 registro (foco vigente)
            project_id INTEGER,
            ticket_id INTEGER,
            role_key TEXT,                       -- referencia roles.key
            set_by TEXT DEFAULT 'owner',
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS dev_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event TEXT NOT NULL,                -- 'PreToolUse' | 'PostToolUse' | 'prompt' | 'stop' | ...
            kind TEXT DEFAULT 'event',          -- 'tool' | 'file' | 'command' | 'prompt' | 'status'
            verb TEXT DEFAULT '',                -- 'criou' | 'alterou' | 'leu' | 'executou' | 'perguntou'
            detail TEXT DEFAULT '',             -- texto legivel p/ o chat
            tool TEXT DEFAULT '',               -- nome da ferramenta (Bash, Write, Read...)
            target TEXT DEFAULT '',             -- arquivo/comando/argumento principal
            project_id INTEGER,
            session_id TEXT,
            created_at TEXT NOT NULL
        );
        """
    )
    # migracao: adiciona colunas de identidade visual se nao existirem
    for col in ("color", "icon"):
        try:
            cur.execute(f"ALTER TABLE projects ADD COLUMN {col} TEXT DEFAULT ''")
        except sqlite3.OperationalError:
            pass  # coluna ja existe
    # seed do dev_state
    cur.execute("INSERT OR IGNORE INTO dev_state (id, working, updated_at) VALUES (1, 0, ?)", (_now(),))
    # seed do dev_focus
    cur.execute("INSERT OR IGNORE INTO dev_focus (id, updated_at) VALUES (1, ?)", (_now(),))
    conn.commit()
    release_conn(conn)


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {k: row[k] for k in row.keys()}


def log_history(entity: str, entity_id: int | None, action: str, channel: str, detail: str = "") -> None:
    conn = get_conn()
    conn.execute(
        "INSERT INTO history (entity, entity_id, action, channel, detail, created_at) VALUES (?,?,?,?,?,?)",
        (entity, entity_id, action, channel, detail, _now()),
    )
    conn.commit()
    release_conn(conn)


# ---- Projects ----
def list_projects() -> list[dict]:
    conn = get_conn()
    rows = conn.execute("SELECT * FROM projects ORDER BY status, name").fetchall()
    release_conn(conn)
    return [_row_to_dict(r) for r in rows]


def _project_visual(name: str) -> tuple[str, str]:
    """Cor + icone determinísticos por nome (para a visão mestre)."""
    palette = ["#0052CC", "#7C3AED", "#0891B2", "#16A34A", "#DC2626",
               "#D97706", "#DB2777", "#2563EB", "#0D9488", "#9333EA",
               "#CA8A04", "#475569", "#E11D48"]
    icons = {"gateway": "🛰", "elise": "🤖", "forge": "🔥", "prisma": "💎",
             "research": "🔬", "life": "❤", "test": "🧪", "iso": "💿",
             "universe": "🌌", "cluster": "🧩", "hooks": "🪝", "invest": "📈"}
    h = sum(ord(c) for c in name)
    color = palette[h % len(palette)]
    key = name.lower()
    icon = "📁"
    for k, v in icons.items():
        if k in key:
            icon = v
            break
    return color, icon


def create_project(name: str, folder: str = "", objective: str = "", status: str = "active") -> dict:
    color, icon = _project_visual(name)
    now = _now()
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO projects (name, folder, objective, status, color, icon, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
        (name, folder, objective, status, color, icon, now, now),
    )
    pid = cur.lastrowid
    conn.commit()
    release_conn(conn)
    log_history("project", pid, "create", "api", name)
    return get_project(pid)


def get_project(pid: int) -> dict | None:
    conn = get_conn()
    row = conn.execute("SELECT * FROM projects WHERE id = ?", (pid,)).fetchone()
    release_conn(conn)
    return _row_to_dict(row) if row else None


# ---- Tickets ----
def list_tickets(project_id: int | None = None, status: str | None = None) -> list[dict]:
    conn = get_conn()
    q = "SELECT * FROM tickets"
    args = []
    where = []
    if project_id is not None:
        where.append("project_id = ?"); args.append(project_id)
    if status is not None:
        where.append("status = ?"); args.append(status)
    if where:
        q += " WHERE " + " AND ".join(where)
    q += " ORDER BY priority, id"
    rows = conn.execute(q, args).fetchall()
    release_conn(conn)
    return [_row_to_dict(r) for r in rows]


def create_ticket(project_id: int, title: str, body: str = "", type: str = "feature",
                  status: str = "backlog", priority: int = 2, created_by: str = "owner") -> dict:
    now = _now()
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO tickets (project_id, title, body, type, status, priority, created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (project_id, title, body, type, status, priority, created_by, now, now),
    )
    tid = cur.lastrowid
    # gera code curto
    code = f"T-{tid}"
    conn.execute("UPDATE tickets SET code = ? WHERE id = ?", (code, tid))
    conn.commit()
    release_conn(conn)
    log_history("ticket", tid, "create", "api", f"{code} {type} {title}")
    return get_ticket(tid)


def get_ticket(tid: int) -> dict | None:
    conn = get_conn()
    row = conn.execute("SELECT * FROM tickets WHERE id = ?", (tid,)).fetchone()
    release_conn(conn)
    return _row_to_dict(row) if row else None


def move_ticket(tid: int, status: str, channel: str = "api") -> dict | None:
    if status not in TICKET_STATUS:
        raise ValueError(f"status invalido: {status}")
    now = _now()
    conn = get_conn()
    conn.execute("UPDATE tickets SET status = ?, updated_at = ? WHERE id = ?", (status, now, tid))
    conn.commit()
    release_conn(conn)
    t = get_ticket(tid)
    log_history("ticket", tid, "move", channel, f"{t['code']} -> {status}" if t else "")
    # rastreabilidade no dev_log (visivel no SSE / Log ao vivo)
    db_emit_move_log(tid, status, channel)
    return t


def db_emit_move_log(tid: int, status: str, channel: str) -> None:
    t = get_ticket(tid)
    if not t:
        return
    verb = "aprovou" if status == "aprovado" else "moveu"
    add_dev_log(
        event="MoveTicket", kind="status", verb=verb,
        detail=f"{t['code']} -> {status}", tool="board",
        target=t["title"], project_id=t["project_id"],
    )


def move_tickets_bulk(ids: list[int], status: str, channel: str = "web") -> int:
    """Aprovação/transição em lote. idempotente: ignora ids invalidos.
    Retorna o numero de tickets efetivamente movidos."""
    if status not in TICKET_STATUS:
        raise ValueError(f"status invalido: {status}")
    ids = [int(i) for i in ids if i]
    if not ids:
        return 0
    now = _now()
    placeholders = ",".join("?" * len(ids))
    conn = get_conn()
    # so os que realmente mudam de status
    rows = conn.execute(
        f"SELECT id, code, status FROM tickets WHERE id IN ({placeholders})", ids
    ).fetchall()
    moved = 0
    for r in rows:
        if r["status"] != status:
            conn.execute(
                "UPDATE tickets SET status = ?, updated_at = ? WHERE id = ?",
                (status, now, r["id"]),
            )
            log_history("ticket", r["id"], "move", channel, f"{r['code']} -> {status}")
            moved += 1
    conn.commit()
    # rastreabilidade no dev_log (visivel no SSE / Log ao vivo)
    if moved:
        for r in rows:
            if r["status"] != status:
                db_emit_move_log(r["id"], status, channel)
    release_conn(conn)
    return moved


def add_comment(tid: int, author: str, text: str) -> dict:
    now = _now()
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO comments (ticket_id, author, text, created_at) VALUES (?,?,?,?)",
        (tid, author, text, now),
    )
    cid = cur.lastrowid
    conn.commit()
    release_conn(conn)
    log_history("ticket", tid, "comment", author, text[:120])
    conn = get_conn()
    row = conn.execute("SELECT * FROM comments WHERE id = ?", (cid,)).fetchone()
    release_conn(conn)
    return _row_to_dict(row)


def list_comments(tid: int) -> list[dict]:
    conn = get_conn()
    rows = conn.execute("SELECT * FROM comments WHERE ticket_id = ? ORDER BY id", (tid,)).fetchall()
    release_conn(conn)
    return [_row_to_dict(r) for r in rows]


# ---- Dev state ----
def update_dev_state(working: bool, project_id: int | None = None, ticket_id: int | None = None,
                     last_event: str = "", session_id: str = "", cwd: str = "") -> dict:
    now = _now()
    conn = get_conn()
    conn.execute(
        """INSERT INTO dev_state (id, working, project_id, ticket_id, last_event, last_activity_at, session_id, updated_at)
           VALUES (1, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
             working=excluded.working, project_id=excluded.project_id, ticket_id=excluded.ticket_id,
             last_event=excluded.last_event, last_activity_at=excluded.last_activity_at,
             session_id=excluded.session_id, updated_at=excluded.updated_at""",
        (1 if working else 0, project_id, ticket_id, last_event, now, session_id, now),
    )
    conn.commit()
    release_conn(conn)
    return get_dev_state()


def get_dev_state() -> dict:
    conn = get_conn()
    row = conn.execute("SELECT * FROM dev_state WHERE id = 1").fetchone()
    release_conn(conn)
    return _row_to_dict(row) if row else {"working": 0}


# ---- Memory (canal-independente) ----
def create_memory(type: str, title: str, body: str = "", tags: str = "", created_by: str = "owner") -> dict:
    now = _now()
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO memory (type, title, body, tags, created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
        (type, title, body, tags, created_by, now, now),
    )
    mid = cur.lastrowid
    conn.commit()
    release_conn(conn)
    log_history("memory", mid, "create", "api", title)
    return get_memory(mid)


def get_memory(mid: int) -> dict | None:
    conn = get_conn()
    row = conn.execute("SELECT * FROM memory WHERE id = ?", (mid,)).fetchone()
    release_conn(conn)
    return _row_to_dict(row) if row else None


def list_memory(type: str | None = None) -> list[dict]:
    conn = get_conn()
    if type:
        rows = conn.execute("SELECT * FROM memory WHERE type = ? ORDER BY id DESC", (type,)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM memory ORDER BY id DESC").fetchall()
    release_conn(conn)
    return [_row_to_dict(r) for r in rows]


def recent_history(limit: int = 30) -> list[dict]:
    conn = get_conn()
    rows = conn.execute("SELECT * FROM history ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    release_conn(conn)
    return [_row_to_dict(r) for r in rows]


# ---- Roles (catálogo de funções do Dev) ----
def seed_roles() -> None:
    """Insere as funções padrao se a tabela estiver vazia."""
    defaults = [
        ("implementador", "Implementador",
         "Executa a task aprovada: coda, testa e entrega em review.",
         "So atua em tickets APROVADOS ou EM_DEV. Nao muda escopo sem aprovar. Faz commit pequeno e testavel. Move para review quando pronto.",
         "feature, melhoria, tech-debt"),
        ("revisor", "Revisor de Código",
         "Revisa diffs/PRs e aponta problemas. NÃO implementa.",
         "Apenas revisa codigo alheio. Aponta bugs, quebras de padrao e riscos. Nunca escreve feature sem ordem explicita. Comenta no ticket.",
         "tech-debt, melhoria"),
        ("arquiteto", "Arquiteto",
         "Foca em design/estrutura, decide padroes e documenta. Nao coda feature.",
         "Define estrutura de pastas, contratos de API e padroes. Documenta decisoes. Nao implementa feature sem ser promovido a Implementador.",
         "tech-debt"),
        ("bug_hunter", "Caçador de Bugs",
         "Prioriza tickets type=bug: reproduz, isola e corrige.",
         "Foca exclusivamente em bugs. Reproduz antes de corrigir. Escreve teste que falha antes do fix. Reporta root cause no comentario.",
         "bug"),
        ("qa", "QA",
         "Valida, escreve casos de teste e reporta falhas.",
         "Testa comportamento esperado. Escreve testes de regressao. Reporta falhas como comentario ou novo ticket bug. Nao corrige sem ordem.",
         "bug, feature"),
    ]
    conn = get_conn()
    cur = conn.execute("SELECT COUNT(*) AS n FROM roles")
    if cur.fetchone()["n"] == 0:
        now = _now()
        for key, label, desc, rules, hint in defaults:
            conn.execute(
                "INSERT INTO roles (key, label, description, rules, focus_hint, created_at) VALUES (?,?,?,?,?,?)",
                (key, label, desc, rules, hint, now),
            )
        conn.commit()
    release_conn(conn)


def list_roles() -> list[dict]:
    conn = get_conn()
    rows = conn.execute("SELECT * FROM roles ORDER BY id").fetchall()
    release_conn(conn)
    return [_row_to_dict(r) for r in rows]


def get_role(key: str) -> dict | None:
    conn = get_conn()
    row = conn.execute("SELECT * FROM roles WHERE key = ?", (key,)).fetchone()
    release_conn(conn)
    return _row_to_dict(row) if row else None


# ---- Dev focus (projeto ▸ ticket ▸ funcao vigente) ----
def set_dev_focus(project_id: int | None = None, ticket_id: int | None = None,
                  role_key: str | None = None, set_by: str = "owner") -> dict:
    now = _now()
    conn = get_conn()
    conn.execute(
        """INSERT INTO dev_focus (id, project_id, ticket_id, role_key, set_by, updated_at)
           VALUES (1, ?, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
             project_id=excluded.project_id, ticket_id=excluded.ticket_id,
             role_key=excluded.role_key, set_by=excluded.set_by, updated_at=excluded.updated_at""",
        (project_id, ticket_id, role_key, set_by, now),
    )
    conn.commit()
    release_conn(conn)
    f = get_dev_focus()
    bits = []
    if project_id:
        p = get_project(project_id)
        bits.append(f"proj:{p['name']}" if p else f"proj:{project_id}")
    if ticket_id:
        t = get_ticket(ticket_id)
        bits.append(f"ticket:{t['code'] if t else ticket_id}")
    if role_key:
        r = get_role(role_key)
        bits.append(f"role:{r['label'] if r else role_key}")
    log_history("dev", 1, "focus", set_by, " · ".join(bits))
    return f


def get_dev_focus() -> dict:
    conn = get_conn()
    row = conn.execute("SELECT * FROM dev_focus WHERE id = 1").fetchone()
    release_conn(conn)
    if not row:
        return {"project_id": None, "ticket_id": None, "role_key": None}
    f = _row_to_dict(row)
    # anexa nomes legiveis
    if f.get("project_id"):
        p = get_project(f["project_id"])
        f["project_name"] = p["name"] if p else None
    if f.get("ticket_id"):
        t = get_ticket(f["ticket_id"])
        f["ticket_code"] = t["code"] if t else None
        f["ticket_title"] = t["title"] if t else None
    if f.get("role_key"):
        r = get_role(f["role_key"])
        f["role_label"] = r["label"] if r else None
    return f


# ---- Dev log (rastreabilidade total do que o Dev faz) ----
def add_dev_log(event: str, kind: str = "event", verb: str = "", detail: str = "",
                tool: str = "", target: str = "", project_id: int | None = None,
                session_id: str = "") -> dict:
    now = _now()
    conn = get_conn()
    cur = conn.execute(
        """INSERT INTO dev_log (event, kind, verb, detail, tool, target, project_id, session_id, created_at)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (event, kind, verb, detail, tool, target, project_id, session_id, now),
    )
    lid = cur.lastrowid
    conn.commit()
    release_conn(conn)
    # tambem registra no audit trail geral (history)
    log_history("dev", lid, event, "dev", f"{verb} {detail}"[:200])
    return {"id": lid}


def recent_dev_log(limit: int = 200) -> list[dict]:
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM dev_log ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    release_conn(conn)
    # ordem cronologica (mais antigo primeiro) para o chat
    return list(reversed([_row_to_dict(r) for r in rows]))


# ---- Dev log streaming (SSE) ----
def latest_dev_log_id() -> int:
    conn = get_conn()
    row = conn.execute("SELECT MAX(id) AS m FROM dev_log").fetchone()
    release_conn(conn)
    return row["m"] or 0


def dev_log_after(last_id: int, limit: int = 50) -> list[dict]:
    """Linhas do dev_log com id > last_id (para SSE push incremental)."""
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM dev_log WHERE id > ? ORDER BY id ASC LIMIT ?", (last_id, limit)
    ).fetchall()
    release_conn(conn)
    return [_row_to_dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Captura do "pensando e respondendo" do Dev a partir do transcript do Claude Code.
# O Claude Code NAO expoe o texto da resposta nem o thinking em nenhum hook; a unica
# fonte e o arquivo de transcript JSONL que ele grava por sessao em
#   ~/.claude/projects/<projeto-codificado>/<session_id>.jsonl
# Cada linha e um objeto {type, message:{role,content}, ...}. Mensagens do assistant
# tem content em lista de blocos: {type:"thinking",thinking:...} e {type:"text",text:...}.
# ---------------------------------------------------------------------------
def _encode_project_dir(cwd: str | None) -> str:
    """Codifica um caminho de pasta para o formato de pasta do Claude Code.

    Ex.: C:\\dev\\foo -> C--dev-foo  (barras viram '-', ':' some)."""
    if not cwd:
        return ""
    s = cwd.replace(":", "").replace("\\", "-").replace("/", "-")
    # colapsa tracos duplos que possam ter surgido
    while "--" in s:
        s = s.replace("--", "-")
    return s.strip("-")


def find_session_transcript(session_id: str, cwd: str | None = None) -> str | None:
    """Localiza o arquivo .jsonl da sessao.

    Tenta, em ordem:
      1. Pasta do projeto derivada do cwd (mais preciso).
      2. Procura global em todos os projetos por '<session_id>.jsonl'.
    Retorna o caminho ou None.
    """
    base = Path.home() / ".claude" / "projects"
    if not base.exists():
        return None
    if cwd:
        proj_dir = base / _encode_project_dir(cwd)
        cand = proj_dir / f"{session_id}.jsonl"
        if cand.exists():
            return str(cand)
    # fallback: procura em qualquer projeto
    import glob
    for cand in glob.glob(str(base / "**" / f"{session_id}.jsonl"), recursive=True):
        return cand
    return None


def extract_session_answer(session_id: str, cwd: str | None = None,
                           max_blocks: int = 6) -> dict | None:
    """Le o transcript da sessao e devolve a ULTIMA resposta completa do Dev.

    Retorna {"text": "...", "thinking": "...", "at": "isotimestamp", "source": "transcript"}
    ou None se nao houver resposta ou o arquivo nao for encontrado.
    Pega o ultimo bloco 'assistant' que contenha texto (ou thinking) valido.
    """
    path = find_session_transcript(session_id, cwd)
    if not path:
        return None
    last_text = ""
    last_think = ""
    last_at = ""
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
                t_acc = ""
                k_acc = ""
                for blk in content:
                    if not isinstance(blk, dict):
                        continue
                    if blk.get("type") == "text" and blk.get("text"):
                        t_acc += blk["text"]
                    elif blk.get("type") == "thinking" and blk.get("thinking"):
                        k_acc += blk["thinking"]
                # so considera se trouxe algo novo
                if t_acc.strip() or k_acc.strip():
                    last_text = t_acc
                    last_think = k_acc
                    last_at = o.get("timestamp", "")
    except OSError:
        return None
    if not last_text.strip() and not last_think.strip():
        return None
    return {
        "text": last_text.strip(),
        "thinking": last_think.strip(),
        "at": last_at,
        "source": "transcript",
        "session_id": session_id,
    }


if __name__ == "__main__":
    init_db()
    print("DB inicializado:", DB_PATH)
