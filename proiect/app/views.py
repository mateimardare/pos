"""View layer: resource representations (output DTOs) with HATEOAS links.

Every representation carries at least `self` and `parent`. Extra links depend on the
caller's role and on the resource state (e.g. a script without uploaded content
offers no `run` link). Links to the other service (Job Management <-> Job Status) are absolute,
built from MANAGER_URL / JOB_STATUS_URL.
"""
from typing import Any, Iterable, Optional
from urllib.parse import urlencode

from .common import BASE, JOBS_BASE
from .config import settings
from .security import Principal, Role


def link(href: str, method: Optional[str] = None, **extra: Any) -> dict:
    d: dict[str, Any] = {"href": href}
    if method:
        d["type"] = method
    d.update(extra)
    return d


def _iso(dt) -> Optional[str]:
    return dt.isoformat() if dt else None


# ---------------------------------------------------------------- collections
def collection(name: str, items: list[dict], *, href: str, parent: str, page: int,
               items_per_page: int, total: int, query: Optional[dict] = None,
               extra_links: Optional[dict] = None) -> dict:
    query = {k: v for k, v in (query or {}).items() if v is not None}
    last = max(1, -(-total // items_per_page))

    def page_href(p: int) -> str:
        return f"{href}?{urlencode({**query, 'page': p, 'items_per_page': items_per_page})}"

    links = {"self": link(page_href(page)), "parent": link(parent),
             "first": link(page_href(1)), "last": link(page_href(last))}
    if page > 1:
        links["prev"] = link(page_href(min(page - 1, last)))
    if page < last:
        links["next"] = link(page_href(page + 1))
    links.update(extra_links or {})
    return {
        "_embedded": {name: items},
        "page": {"number": page, "items_per_page": items_per_page,
                 "total_items": total, "total_pages": last},
        "_links": links,
    }


# ---------------------------------------------------------------- computers
def _user_refs(users: Iterable[dict]) -> list[dict]:
    """DTO aggregation: the maintainers assigned to a computer / cluster."""
    return [{"id": str(u["_id"]), "id_user_grpc": u.get("id_user_grpc"), "username": u.get("username"),
             "_links": {"self": link(f"{BASE}/users/{u['_id']}")}} for u in users]


def computer(doc: dict, principal: Principal, clusters: Iterable[dict] = (), users: Iterable[dict] = ()) -> dict:
    clusters = list(clusters)
    cid = str(doc["_id"])
    self_href = f"{BASE}/computers/{cid}"
    links = {
        "self": link(self_href),
        "parent": link(f"{BASE}/computers"),
        "scripts": link(f"{self_href}/scripts"),
        "active-scripts": link(f"{self_href}/scripts?is_active=true"),
    }
    if principal.is_admin:
        links["replace"] = link(self_href, "PUT")
        links["update"] = link(self_href, "PATCH")
        links["delete"] = link(self_href, "DELETE")
        links["assign-user"] = link(f"{self_href}/users/{{id_user_grpc}}", "PUT", templated=True,
                                    body={"username": "..."})
        if not clusters:   # scripts of a cluster member are managed at cluster level
            links["attach-script"] = link(f"{self_href}/scripts/{{scriptId}}", "PUT", templated=True)
    return {
        "id": cid,
        "hostname": doc["hostname"],
        "ip_address": doc["ip_address"],
        "ssh_port": doc.get("ssh_port", 22),
        "ssh_user": doc.get("ssh_user"),
        "description": doc.get("description"),
        "status": doc.get("status", "unknown"),
        "last_seen": _iso(doc.get("last_seen")),
        "scripts_count": len(doc.get("scripts", [])),
        # DTO aggregation: the subgroups this station belongs to
        "clusters": [{"id": str(c["_id"]), "name": c["name"],
                      "_links": {"self": link(f"{BASE}/clusters/{c['_id']}")}} for c in clusters],
        "users": _user_refs(users),
        "_links": links,
    }


def computer_script(computer_id: str, entry: dict, script: Optional[dict], verbose: bool,
                    kind: str = "computers") -> dict:
    """One script attached to a computer (or, with kind='clusters', to a cluster)."""
    owner = f"{BASE}/{kind}/{computer_id}"
    sid = str(entry["script_id"])
    rep: dict[str, Any] = {"script_id": sid, "is_active": entry.get("is_active", True)}
    if verbose and script is not None:
        rep.update({
            "name": script["name"],
            "description": script.get("description"),
            "interpreter": script.get("interpreter", "bash"),
            "filename": script.get("filename"),
            "storage_path": script.get("storage_path"),
            "has_content": bool(script.get("storage_path")),
            "marked_for_deletion": script.get("marked_for_deletion", False),
        })
    rep["_links"] = {
        "self": link(f"{owner}/scripts/{sid}"),
        "parent": link(f"{owner}/scripts"),
        "script": link(f"{BASE}/scripts/{sid}"),
        kind[:-1]: link(owner),
    }
    return rep


# ---------------------------------------------------------------- clusters
def cluster(doc: dict, principal: Principal, computers: Iterable[dict] = (), users: Iterable[dict] = ()) -> dict:
    cid = str(doc["_id"])
    self_href = f"{BASE}/clusters/{cid}"
    links = {
        "self": link(self_href),
        "parent": link(f"{BASE}/clusters"),
        "computers": link(f"{self_href}/computers"),
        "scripts": link(f"{self_href}/scripts"),
    }
    if principal.role == Role.MAINTAINER:
        links["run-script"] = link(f"{BASE}/tasks", "POST", body={"id_script": "{scriptId}", "cluster_id": cid})
    if principal.is_admin:
        links["replace"] = link(self_href, "PUT")
        links["update"] = link(self_href, "PATCH")
        links["delete"] = link(self_href, "DELETE")
        links["add-computer"] = link(f"{self_href}/computers/{{computerId}}", "PUT", templated=True)
        links["attach-script"] = link(f"{self_href}/scripts/{{scriptId}}", "PUT", templated=True)
        links["assign-user"] = link(f"{self_href}/users/{{id_user_grpc}}", "PUT", templated=True,
                                    body={"username": "..."})
    return {
        "id": cid,
        "name": doc["name"],
        "description": doc.get("description"),
        "scripts": [{"script_id": str(e["script_id"]), "is_active": e.get("is_active", True)}
                    for e in doc.get("scripts", [])],
        "users": _user_refs(users),
        "computers": [{"id": str(c["_id"]), "hostname": c["hostname"],
                       "status": c.get("status", "unknown"),
                       "_links": {"self": link(f"{BASE}/computers/{c['_id']}")}} for c in computers],
        "_links": links,
    }


# ---------------------------------------------------------------- users
def user(doc: dict, computers: Iterable[dict] = (), clusters: Iterable[dict] = ()) -> dict:
    """A maintainer known to this service, with the computers / clusters assigned to them."""
    uid = str(doc["_id"])
    return {
        "id": uid,
        "id_user_grpc": doc.get("id_user_grpc"),
        "username": doc.get("username"),
        "role": doc.get("role", "maintainer"),
        "id_comp_clust": [{"id": str(e["id"]), "type": e["type"]} for e in doc.get("id_comp_clust", [])],
        "computers": [{"id": str(c["_id"]), "hostname": c["hostname"],
                       "_links": {"self": link(f"{BASE}/computers/{c['_id']}")}} for c in computers],
        "clusters": [{"id": str(c["_id"]), "name": c["name"],
                      "_links": {"self": link(f"{BASE}/clusters/{c['_id']}")}} for c in clusters],
        "_links": {"self": link(f"{BASE}/users/{uid}"), "parent": link(f"{BASE}/users")},
    }


# ---------------------------------------------------------------- scripts
def script(doc: dict, principal: Principal) -> dict:
    sid = str(doc["_id"])
    self_href = f"{BASE}/scripts/{sid}"
    has_content = bool(doc.get("storage_path"))
    marked = doc.get("marked_for_deletion", False)
    links = {"self": link(self_href), "parent": link(f"{BASE}/scripts"),
             "tasks": link(f"{settings.job_status_url}/tasks?scriptId={sid}")}
    if has_content:
        links["content"] = link(f"{self_href}/content")
    if principal.is_admin:
        links["replace"] = link(self_href, "PUT")
        links["update"] = link(self_href, "PATCH")
        links["delete"] = link(self_href, "DELETE")
        links["upload-content"] = link(f"{self_href}/content", "PUT")
    else:
        if has_content and not marked:
            links["run"] = link(f"{BASE}/tasks", "POST", body={"id_script": sid})
        if not marked:
            links["mark-for-deletion"] = link(self_href, "PATCH", body={"marked_for_deletion": True})
    return {
        "id": sid,
        "name": doc["name"],
        "description": doc.get("description"),
        "interpreter": doc.get("interpreter", "bash"),
        "filename": doc.get("filename"),
        "storage_path": doc.get("storage_path"),
        "size": doc.get("size"),
        "sha256": doc.get("sha256"),
        "marked_for_deletion": marked,
        "deletion_requested_by": doc.get("deletion_requested_by"),
        "created_at": _iso(doc.get("created_at")),
        "updated_at": _iso(doc.get("updated_at")),
        "_links": links,
    }


# ---------------------------------------------------------------- task history
def task(doc: dict, username: Optional[str], script_name: Optional[str], target_name: Optional[str] = None,
         with_results: bool = False, hostnames: Optional[dict] = None, jobs_base: str = JOBS_BASE) -> dict:
    """A task (lab 4, Table 1). `results` only in the single-task representation.

    self/parent point into the Job Status Service (relative there; the Job Management service passes
    jobs_base=JOB_STATUS_URL); script/target/computer links point into the Job Management service."""
    tid = str(doc["_id"])
    tgt = doc["target"]
    mgr = settings.manager_url
    tgt_href = f"{mgr}/{'clusters' if tgt['type'] == 'cluster' else 'computers'}/{tgt['id']}"
    out = {
        "id": tid,                                      # the job id
        "id_user": str(doc["id_user"]),
        "username": username,
        "id_script": str(doc["id_script"]),
        "script_name": script_name,
        "target": {"id": str(tgt["id"]), "type": tgt["type"], "name": target_name},
        "date": _iso(doc.get("date")),
        "state": doc.get("state", "pending"),          # missing state == pending
        "status": doc.get("status"),                    # succeeded | failed | partial, once finished
        "notification": doc.get("notification"),
        "_links": {
            "self": link(f"{jobs_base}/tasks/{tid}"),
            "parent": link(f"{jobs_base}/tasks"),
            "script": link(f"{mgr}/scripts/{doc['id_script']}"),
            "target": link(tgt_href),
        },
    }
    if with_results and "results" in doc:
        hostnames = hostnames or {}
        out["results"] = [{"id_comp": str(r["id_comp"]), "computer": hostnames.get(r["id_comp"]),
                           "exit_code": r.get("exit_code"), "stdout": r.get("stdout", ""),
                           "stderr": r.get("stderr", ""), "finished_at": _iso(r.get("finished_at")),
                           "_links": {"computer": link(f"{mgr}/computers/{r['id_comp']}")}}
                          for r in doc["results"]]
    return out


# ---------------------------------------------------------------- script requests
def script_request(doc: dict, principal: Principal) -> dict:
    rid = str(doc["_id"])
    self_href = f"{BASE}/script-requests/{rid}"
    links = {"self": link(self_href), "parent": link(f"{BASE}/script-requests")}
    if principal.is_admin and doc["status"] == "pending":
        links["decide"] = link(self_href, "PATCH")
        links["create-script"] = link(f"{BASE}/scripts", "POST")
    return {
        "id": rid,
        "name": doc["name"],
        "description": doc["description"],
        "justification": doc.get("justification"),
        "requested_by": doc["requested_by"],
        "status": doc["status"],
        "decided_by": doc.get("decided_by"),
        "comment": doc.get("comment"),
        "created_at": _iso(doc.get("created_at")),
        "decided_at": _iso(doc.get("decided_at")),
        "_links": links,
    }
