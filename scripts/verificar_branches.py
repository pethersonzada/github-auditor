#!/usr/bin/env python3
"""Encontra branches com commits de bots e simula cada uma separadamente."""
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request


def get(path, token):
    req = urllib.request.Request(
        "https://api.github.com" + path,
        headers={"Authorization": "Bearer " + token,
                 "Accept": "application/vnd.github+json",
                 "User-Agent": "github-auditor"},
    )
    with urllib.request.urlopen(req, timeout=60) as response:
        return json.load(response)


def pages(path, token):
    page = 1
    while True:
        sep = "&" if "?" in path else "?"
        items = get(path + sep + "per_page=100&page=" + str(page), token)
        if not isinstance(items, list):
            raise RuntimeError("Resposta inesperada da API.")
        yield from items
        if len(items) < 100:
            break
        page += 1


def bot(identity, account):
    identity, account = identity or {}, account or {}
    if account.get("type", "").lower() == "bot":
        return True
    value = " ".join(str(x or "") for x in
                     (identity.get("name"), identity.get("email"), account.get("login"))).lower()
    return any(x in value for x in
               ("[bot]", "github-actions", "github actions", "dependabot", "renovate"))


def main():
    repo = os.environ["REPO"].strip()
    token = os.environ["AUDITOR_TOKEN"]
    if not re.fullmatch(r"pethersonzada/[A-Za-z0-9_.-]+", repo):
        sys.exit("Repositorio invalido.")
    info = get("/repos/" + repo, token)
    if info.get("private"):
        sys.exit("Varredura em lote limitada a repositorios publicos para proteger logs.")
    prefix = "/repos/" + urllib.parse.quote(repo, safe="/")
    branches = list(pages(prefix + "/branches", token))
    findings = {}
    seen = {}
    for branch in branches:
        name = branch["name"]
        shas = []
        for item in pages(prefix + "/commits?sha=" + urllib.parse.quote(name, safe=""), token):
            sha = item["sha"]
            if sha not in seen:
                data = item.get("commit") or {}
                seen[sha] = bot(data.get("author"), item.get("author")) or bot(
                    data.get("committer"), item.get("committer"))
            if seen[sha]:
                shas.append(sha)
        if shas:
            findings[name] = shas
    results = []
    for name, shas in findings.items():
        with tempfile.TemporaryDirectory(prefix="auditoria-branch-") as folder:
            env = dict(os.environ, BRANCH=name, MODE="simular",
                       EXPECTED="", CONFIRMATION="")
            proc = subprocess.run(
                [sys.executable, str(pathlib.Path(__file__).with_name("corrigir_autoria.py"))],
                cwd=folder, env=env, text=True, capture_output=True)
            results.append({"branch": name, "bot_commits": len(shas),
                            "simulation_passed": proc.returncode == 0,
                            "reason": proc.stderr.strip()[-400:] if proc.returncode else ""})
    pathlib.Path("relatorios").mkdir(exist_ok=True)
    public_report = {"repository": repo, "branches_checked": len(branches),
                     "branches_with_bots": len(findings), "results": results}
    pathlib.Path("relatorios/varredura-branches.json").write_text(
        json.dumps(public_report, ensure_ascii=False, indent=2), encoding="utf-8")
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
        out.write("## Verificacao de todas as branches\n\n")
        out.write("Repositorio: `" + repo + "`\n\n")
        out.write("Branches verificadas: **" + str(len(branches)) + "**; com bots: **" +
                  str(len(findings)) + "**.\n\n")
        out.write("| Branch | Commits de bots | Simulacao |\n|---|---:|---|\n")
        for r in results:
            name = r["branch"].replace("|", "/").replace("\n", " ")
            out.write("| `" + name + "` | " + str(r["bot_commits"]) +
                      " | " + ("Passou" if r["simulation_passed"] else "Bloqueada") + " |\n")
        out.write("\nNenhum push foi realizado. Consulte o JSON para motivos de bloqueio.\n")
    print("Branches verificadas:", len(branches),
          "| com bots:", len(findings),
          "| simulacoes aprovadas:", sum(x["simulation_passed"] for x in results))
    if any(not x["simulation_passed"] for x in results):
        sys.exit("Uma ou mais simulacoes foram bloqueadas. Consulte o relatorio.")


if __name__ == "__main__":
    main()
