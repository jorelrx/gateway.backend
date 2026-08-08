import json, urllib.request

B = "http://127.0.0.1:8787"

PROJECTS = [
    ("Agente Elise", r"C:\dev\Agente Elise", "Agente de IA (pasta com espaço)"),
    ("agente-elise", r"C:\dev\agente-elise", "Agente de IA (pasta minuscula) — possivel duplicata de 'Agente Elise'"),
    ("claude-code-hooks", r"C:\dev\claude-code-hooks", "Hooks do Claude Code / servidor de eventos"),
    ("cluster-forge-plataform", r"C:\dev\cluster-forge-plataform", "Plataforma Cluster Forge"),
    ("forge-videos", r"C:\dev\forge-videos", "Geracao de videos (forge)"),
    ("ISO-debian", r"C:\dev\ISO-debian", "Imagem ISO Debian customizada"),
    ("LifeCore", r"C:\dev\LifeCore", "Core de life/log pessoal"),
    ("PrismaPrimeInvest", r"C:\dev\PrismaPrimeInvest", "Investimentos Prisma Prime"),
    ("PrismaPrimeMarketAPI", r"C:\dev\PrismaPrimeMarketAPI", "API de mercado Prisma Prime"),
    ("research", r"C:\dev\research", "Pesquisa/estudos"),
    ("Teste", r"C:\dev\Teste", "Projeto de teste"),
    ("UniverseMine", r"C:\dev\UniverseMine", "Universe Mine (vazio?)"),
]


def post(path, data):
    req = urllib.request.Request(
        B + path, data=json.dumps(data).encode(),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(req) as r:
        return json.loads(r.read().decode())


def get(path):
    with urllib.request.urlopen(B + path) as r:
        return json.loads(r.read().decode())


existing = {p["name"] for p in get("/api/projects")}
created = 0
for name, folder, obj in PROJECTS:
    if name in existing:
        print(f"  ja existe: {name}")
        continue
    p = post("/api/projects", {"name": name, "folder": folder, "objective": obj})
    print(f"  criado id={p['id']}: {name}")
    created += 1

print(f"Pronto. {created} novos projetos (de {len(PROJECTS)}).")
