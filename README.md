# 🚪 Gateway Central — Dono & Dev

Sua máquina é o **servidor/gateway**. Tudo passa por ele: dashboard, Telegram,
app estilo Jira, o Dev (Claude Code) e o Hermes (backmind). O estado vive **só
aqui** (SQLite) — os canais são apenas janelas. Canal-independente por design.

## Arquitetura
```
   MÁQUINA (servidor)  ── FastAPI + SQLite (fonte de verdade)
        │
   ┌────┼────────────┬──────────────┬──────────────┐
 🖥️ Dash   📱 Jira-like   💬 Telegram     🤖 Dev(Claude)   🧠 Hermes
 (web)     (app/web)    (bot/Hermes)    (hooks+API)    (backmind)
        └── todos falam com a MESMA API REST ──┘
```
Acessível de fora depois via Tailscale / VPS / Hermes Cloud (hoje: localhost).

## Como subir
```bash
cd C:\dev\gateway
python main.py          # cria gateway.db se nao existir
# ou (recomendado):
uvicorn main:app --host 127.0.0.1 --port 8787
```
Atalho: `C:\Users\jNull\HUB\iniciar-dashboard.bat` (sobe o gateway + dashboard).

## Endpoints (API REST — conecte qualquer canal aqui)
- `GET  /api/projects` · `POST /api/projects`
- `GET  /api/projects/{id}/tickets` · `POST /api/tickets`
- `POST /api/tickets/{id}/move`  `{status, channel}`  → colunas: backlog/aprovado/em_dev/review/done
- `GET/POST /api/tickets/{id}/comments`  → Dono↔Dev, qualquer canal (author=owner|dev|hermes|channel:xxx)
- `GET  /api/dev/state` · `POST /api/dev/state`
- `GET/POST /api/memory`  → memória conectada, canal-independente (note|decision|context|feedback)
- `GET  /api/history`  → audit trail de tudo que passou pelo gateway
- `POST /hook`  → recebe hooks do Claude Code (PreToolUse etc.) → atualiza dev_state
- `GET  /status` · `GET  /dash` (Kanban visual)

## Kanban (colunas)
`backlog → aprovado → em_dev → review → done`
Regra de negócio: o **Dono** aprova (move pra `aprovado`); o **Dev** só trabalha
o que está `aprovado` e move pra `em_dev`→`review`; o **Dono** fecha em `done`.

## Estado atual (testado)
- Projeto + ticket + comentário + memória + hook do Dev → todos validados via API.
- Dashboard Kanban lendo do SQLite: 5 colunas, card T-1 em "Aprovado", badge TRABALHANDO.
