"""Match official MiSTer builds to repositories listed by the distribution itself."""
import hashlib
import json
import re
import subprocess
from collections import defaultdict
from pathlib import PurePosixPath
from urllib.parse import unquote

WIKI = "https://raw.githubusercontent.com/wiki/MiSTer-devel/Wiki_MiSTer/Cores.md"
DIST = "MiSTer-devel/Distribution_MiSTer"


# Both projects ship MSX_YYYYMMDD.rbf. GitHub repository IDs survive renames.
# The archived project removed releases/ after its last release.
MSX_PROJECTS = {
    "MDEwOlJlcG9zaXRvcnkxMDUyOTUwMzM=": ("MSX", "bb1301693478dc2b4fe1ab5f9528f446a1a8816c"),
    "R_kgDOIiLORw": ("MSX1", "HEAD"),
}


def wiki_projects(markdown):
    projects = set()
    section = None
    for line in markdown.splitlines():
        if "arcade_list_start" in line:
            section = "arcade"
        elif "cores_list_start" in line:
            section = "system"
        elif "_list_end" in line:
            section = None
        elif section and line.lstrip().startswith("|"):
            first_cell = line.split("|")[1]
            match = re.search(r"\]\(https://github\.com/(MiSTer-devel/[\w.-]+(?:/tree/[\w./-]+)?)\s*\)", first_cell, re.I)
            if match:
                projects.add((section, match[1].rstrip("/")))
    if {section for section, _ in projects} != {"arcade", "system"}:
        raise ValueError("The official core list is missing a section")
    return sorted(projects)


def github_trees(requests):
    """Read directory entries and git blob IDs in batches, without downloading cores."""
    trees = []
    for start in range(0, len(requests), 24):
        fields = []
        batch = requests[start:start + 24]
        for i, (repo, ref, directory) in enumerate(batch):
            if repo in MSX_PROJECTS:
                selector = f"node(id:{json.dumps(repo)}){{... on Repository"
            else:
                owner, name = repo.split("/")
                selector = f"repository(owner:{json.dumps(owner)},name:{json.dumps(name)})"
            expression = json.dumps(ref + ":" + directory)
            fields.append(f"r{i}:{selector}"
                          "{id nameWithOwner defaultBranchRef{name} dir:object(expression:" + expression +
                          "){... on Tree{entries{name oid type}}}}" + ("}" if repo in MSX_PROJECTS else ""))
        payload = json.dumps({"query": "{" + " ".join(fields) + "}"})
        proc = subprocess.run(["gh", "api", "graphql", "--input", "-"], input=payload,
                              text=True, encoding="utf-8", capture_output=True, timeout=90)
        if proc.returncode:
            raise RuntimeError("GitHub directory lookup failed: " + proc.stderr.strip()[:350])
        result = json.loads(proc.stdout)
        if result.get("errors"):
            raise RuntimeError("Incomplete GitHub directory lookup")
        for i in range(len(batch)):
            entry = result["data"][f"r{i}"]
            trees.append((entry["id"], entry["nameWithOwner"], entry["defaultBranchRef"]["name"], (entry["dir"] or {}).get("entries", [])))
    return trees


def refresh_official(db, cache_path, http_get, log=print, read_trees=github_trees):
    # The pinned distribution commit connects the feed's MD5 to a Git blob ID.
    # Never compare a moving branch to a snapshot from another revision.
    base = (db.get("base_files_url") or "").rstrip("/")
    revision = re.fullmatch(r"https://raw\.githubusercontent\.com/MiSTer-devel/Distribution_MiSTer/([a-f0-9]{40})", base, re.I)
    if not revision:
        raise ValueError("Official distribution did not supply a pinned revision")
    builds = {p: v["hash"] for p, v in db["files"].items()
              if p.lower().endswith(".rbf") and p.lower().startswith(("_arcade/cores/", "_console/", "_computer/", "_other/"))
              and (not v.get("url") or unquote(v["url"]) == base + "/" + p)}
    if not builds:
        raise ValueError("Official feed contains no core files")
    projects = wiki_projects(http_get(WIKI).decode("utf-8"))
    signature = hashlib.sha256(json.dumps([projects, builds, MSX_PROJECTS], sort_keys=True).encode()).hexdigest()
    old = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
    if old.get("signature") == signature and all(len(v[1]) == 1 for v in old["files"].values()):
        return
    directories = sorted({str(PurePosixPath(path).parent) for path in builds})
    dist_trees = read_trees([(DIST, revision[1], folder) for folder in directories])
    blobs = {folder + "/" + e["name"]: e["oid"] for folder, (_, _, _, entries) in zip(directories, dist_trees)
             for e in entries if e["type"] == "blob"}
    if builds.keys() - blobs.keys():
        raise ValueError("Pinned distribution tree is missing shipped cores")

    requests = []
    for _, project in projects:
        repo, _, location = project.partition("/tree/")
        branch, _, subdir = location.partition("/")
        directory = subdir + "/releases" if subdir else "releases"
        requests.append((repo, branch or "HEAD", directory))
    requests.extend((node, ref, "releases") for node, (_, ref) in MSX_PROJECTS.items())
    sources = projects + [("system", "") for _ in MSX_PROJECTS]
    owners = defaultdict(set)
    project_names = {}
    msx_owners = defaultdict(set)
    for (section, project), (node, name, default, entries) in zip(sources, read_trees(requests)):
        _, tree, location = project.partition("/tree/")
        project = (name + tree + location).removesuffix("/tree/" + default)
        if node in MSX_PROJECTS:
            project_names[node] = name
        for e in entries:
            if e["type"] == "blob" and e["name"].lower().endswith(".rbf"):
                owners[section, e["oid"]].add(project)
                if node in MSX_PROJECTS:
                    msx_owners[e["oid"]].add(node)
    # Keep the verified identity for these exact bytes even if releases/ changes.
    history = old.get("msx_history", {})
    files = {}
    for path, digest in sorted(builds.items()):
        section = "arcade" if path.lower().startswith("_arcade/") else "system"
        choices = sorted(owners[section, blobs[path]])
        if re.fullmatch(r"_Computer/MSX_[0-9]{8}\.rbf", path):
            blob = blobs[path]
            matches = msx_owners[blob]
            if blob not in history and len(matches) == 1 and len(choices) == 1:
                history[blob] = next(iter(matches))
            if history.get(blob) in project_names:
                choices = [project_names[history[blob]]]
        files[path] = [digest, choices]
        if len(choices) != 1 and files[path] != old.get("files", {}).get(path):
            log(f"::warning::Review official core {path}: " + (", ".join(choices) or "no matching project"))
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache_path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"signature": signature, "files": files, "msx_history": history, "msx_projects": project_names}, indent=2) + "\n", encoding="utf-8")
    tmp.replace(cache_path)
    log(f"Official repository matches: {sum(len(v[1]) == 1 for v in files.values())}/{len(files)} builds.")
