#!/usr/bin/env python3
"""Simula e, mediante aprovacao explicita, corrige metadados de commits de bots."""
import base64
import json
import os
import pathlib
import re
import subprocess
import sys
import urllib.parse
import urllib.request

OWNER = "pethersonzada"
NAME = "pethersonzada"
EMAIL = "pethersonzada@gmail.com"


def abort(message):
    raise SystemExit(message)


def git(*args, check=True):
    result = subprocess.run(["git", *args], text=True, capture_output=True)
    if check and result.returncode:
        abort("Falha no Git: " + " ".join(args[:2]) + ". Confira permissoes e protecoes.")
    return result.stdout.strip() if check else result


def api(path, token):
    request = urllib.request.Request(
        "https://api.github.com" + path,
        headers={"Authorization": "Bearer " + token,
                 "Accept": "application/vnd.github+json",
                 "User-Agent": "github-auditor"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def is_bot(name, email):
    value = (name + " " + email).lower()
    return any(part in value for part in
               ("[bot]", "github-actions", "github actions", "dependabot", "renovate"))


def commit_data(sha):
    raw = subprocess.run(["git", "cat-file", "commit", sha], capture_output=True, check=True).stdout
    header, message = raw.split(b"\n\n", 1)
    lines = header.split(b"\n")
    tree = next(x[5:] for x in lines if x.startswith(b"tree "))
    parents = [x[7:] for x in lines if x.startswith(b"parent ")]
    return tree, parents, message, header


def main():
    repo = os.environ["REPO"].strip()
    branch = os.environ["BRANCH"].strip()
    mode = os.environ["MODE"]
    expected = os.environ.get("EXPECTED", "").strip().lower()
    confirmation = os.environ.get("CONFIRMATION", "")
    token = os.environ.get("AUDITOR_TOKEN", "")
    password = os.environ.get("AUDITOR_REPORT_PASSWORD", "")
    if not token or not password:
        abort("Secrets AUDITOR_TOKEN e AUDITOR_REPORT_PASSWORD obrigatorios.")
    if not re.fullmatch(r"pethersonzada/[A-Za-z0-9_.-]+", repo):
        abort("Repositorio fora do proprietario permitido.")
    if not branch or branch.startswith("-") or any(x in branch for x in ("..", "@{", "\\", " ", "~", "^", ":", "?","*","[")):
        abort("Nome de branch invalido.")
    if mode not in ("simular", "aplicar"):
        abort("Modo invalido.")
    if mode == "aplicar" and (not re.fullmatch("[0-9a-f]{40}", expected) or
                             confirmation != "AUTORIZO REESCREVER HISTORICO"):
        abort("Aplicacao requer HEAD da simulacao e confirmacao literal.")

    header = "http.extraheader=AUTHORIZATION: basic " + base64.b64encode(
        ("x-access-token:" + token).encode()).decode()
    url = "https://github.com/" + repo + ".git"
    git("-c", header, "clone", "--quiet", url, "work")
    os.chdir("work")
    git("check-ref-format", "--branch", branch)
    git("config", "user.name", NAME)
    git("config", "user.email", EMAIL)
    for kind in ("AUTHOR", "COMMITTER"):
        ident = git("var", "GIT_" + kind + "_IDENT")
        if NAME not in ident or EMAIL not in ident:
            abort("Identidade Git inesperada.")
    git("-c", header, "fetch", "--quiet", "origin",
        "refs/heads/" + branch + ":refs/heads/auditor-target")
    head = git("rev-parse", "refs/heads/auditor-target")
    if mode == "aplicar" and head != expected:
        abort("HEAD diferente da simulacao; execute outra simulacao.")

    all_shas = git("rev-list", "--reverse", head).splitlines()
    targets = []
    signed = []
    for sha in all_shas:
        tree, parents, message, raw_header = commit_data(sha)
        author = git("show", "-s", "--format=%an%x00%ae%x00%cn%x00%ce", sha).split("\x00")
        if len(author) == 4 and (is_bot(author[0], author[1]) or is_bot(author[2], author[3])):
            targets.append(sha)
        if b"gpgsig " in raw_header or b"mergetag " in raw_header:
            signed.append({"sha": sha, "type": "gpgsig" if b"gpgsig " in raw_header else "mergetag", "bot_target": sha in targets})
    if not targets:
        abort("Nenhum commit de bot nessa branch. Nenhuma alteracao.")
    # Assinaturas embutidas nao sobrevivem a reescrita de SHAs.
    if signed:
        abort("Assinaturas impedem a reescrita: " + json.dumps(signed, ensure_ascii=False) + ". Revisao manual necessaria.")

    pulls = api("/repos/" + repo + "/pulls?state=open&per_page=100", token)
    open_prs = [p["number"] for p in pulls if p["head"]["ref"] == branch and
                p["head"]["repo"] and p["head"]["repo"]["full_name"].lower() == repo.lower()]
    other_branches = {}
    for target in targets:
        refs = git("branch", "-r", "--contains", target).splitlines()
        shared = [r.strip() for r in refs if r.strip() not in
                  ("origin/" + branch, "origin/HEAD -> origin/main")]
        if shared:
            other_branches[target] = shared

    callback = (
        "if commit.original_id in " +
        repr(set(sha.encode() for sha in targets)) + ":\n"
        "    commit.author_name = b'" + NAME + "'\n"
        "    commit.author_email = b'" + EMAIL + "'\n"
        "    commit.committer_name = b'" + NAME + "'\n"
        "    commit.committer_email = b'" + EMAIL + "'\n"
    )
    git("filter-repo", "--force", "--no-gc", "--refs", "refs/heads/auditor-target",
        "--commit-callback", callback)
    new_head = git("rev-parse", "refs/heads/auditor-target")
    mapping = {}
    map_path = pathlib.Path(".git/filter-repo/commit-map")
    for line in map_path.read_text().splitlines()[1:]:
        old, new = line.split()
        if new != "0" * 40:
            mapping[old] = new
    if new_head == head or mapping.get(head) != new_head:
        abort("Simulacao nao produziu historico consistente.")
    for old, new in mapping.items():
        old_tree, old_parents, old_msg, _ = commit_data(old)
        new_tree, new_parents, new_msg, _ = commit_data(new)
        if old_tree != new_tree or old_msg != new_msg:
            abort("Alteracao inesperada no conteudo ou mensagem. Publicacao bloqueada.")
        if [mapping.get(p.decode(), p.decode()).encode() for p in old_parents] != new_parents:
            abort("Estrutura de ancestrais mudou inesperadamente.")
        if old not in targets:
            before = git("show", "-s", "--format=%an%x00%ae%x00%cn%x00%ce", old)
            after = git("show", "-s", "--format=%an%x00%ae%x00%cn%x00%ce", new)
            if before != after:
                abort("Identidade de commit nao selecionado foi alterada.")
    for old in targets:
        new = mapping.get(old)
        if not new:
            abort("Commit selecionado desapareceu.")
        identity = git("show", "-s", "--format=%an%x00%ae%x00%cn%x00%ce", new).split("\x00")
        if identity != [NAME, EMAIL, NAME, EMAIL]:
            abort("Identidade final incorreta.")

    report = {"repository": repo, "branch": branch, "mode": mode,
              "expected_head": head, "new_head": new_head,
              "targets": [{"old": x, "new": mapping[x]} for x in targets],
              "commits_checked": len(mapping), "content_preserved": True,
              "open_pull_requests": open_prs, "shared_branches": other_branches}
    if mode == "aplicar":
        if open_prs or other_branches:
            abort("Existem PRs abertos ou branches compartilhadas. Correcao bloqueada.")
        # O backup aponta para o HEAD original; sua criacao precede o force-with-lease.
        backup = "refs/heads/auditor-backup/" + os.environ["GITHUB_RUN_ID"] + "-" + os.environ["GITHUB_RUN_ATTEMPT"]
        git("-c", header, "push", "--quiet", url, head + ":" + backup)
        git("-c", header, "push", "--quiet",
            "--force-with-lease=refs/heads/" + branch + ":" + head,
            url, new_head + ":refs/heads/" + branch)
        report["backup_ref"] = backup
    os.chdir("..")
    pathlib.Path("relatorios").mkdir(exist_ok=True)
    subprocess.run(
        ["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "200000",
         "-salt", "-out", "relatorios/correcao.json.enc",
         "-pass", "env:AUDITOR_REPORT_PASSWORD"],
        input=json.dumps(report, ensure_ascii=False, indent=2).encode(), check=True)
    summary = os.environ["GITHUB_STEP_SUMMARY"]
    with open(summary, "a", encoding="utf-8") as file:
        file.write("## " + ("Simulacao" if mode == "simular" else "Correcao") + " de autoria\n\n")
        file.write("Repositorio: `" + repo + "`  Branch: `" + branch + "`\n\n")
        file.write("HEAD para confirmar: `" + head + "`\n\n")
        file.write("Commits de bots selecionados: **" + str(len(targets)) + "**\n\n")
        file.write("Arvores, mensagens, pais e identidades restantes: **verificados**.\n\n")
        file.write("PRs abertos: " + str(len(open_prs)) + "; commits em outras branches: " +
                   str(len(other_branches)) + ".\n\n")
        file.write("Relatorio com SHAs completos no artifact criptografado.\n")
    print("Modo:", mode, "| commits corrigidos:", len(targets),
          "| PRs abertos:", len(open_prs), "| commits compartilhados:", len(other_branches))


if __name__ == "__main__":
    main()
