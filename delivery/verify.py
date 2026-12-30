"""Read successful run receipts and archive bytes. Only write delivery/<day>.json."""
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from active_manifest import make_pointer, path, validate_manifest
from art_contracts import LANDSCAPE_POLICY, contract, derive
from public_prompt import validate_public_request

REPO = "nerdflu/morning-brief-art"
MAIN = "refs/heads/main"
LEDGER = ".pipeline/daily-ledger.json"
ZONE = ZoneInfo("Australia/Brisbane")


def guard(condition):
    if not condition:
        raise ValueError("delivery evidence rejected")


def parse(raw):
    def unique(pairs):
        obj = dict(pairs)
        guard(len(obj) == len(pairs))
        return obj
    return json.loads(raw, object_pairs_hook=unique)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


class Direct(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise ValueError("redirect")


def public(url):
    path(url)  # repository allow-list, immutable 40-hex commit
    limit = 32768 if url.endswith(".json") else 20_000_000
    with urllib.request.build_opener(Direct).open(url, timeout=15) as response:
        guard(response.status == 200 and response.geturl() == url)
        data = response.read(limit + 1)
        guard(0 < len(data) <= limit)
        return data


def asset(day, layout, receipt, get, revision=""):
    guard(receipt["verified"] is True and receipt["date"] == day)
    c = contract(layout, LANDSCAPE_POLICY)
    stem = day + ("-revision-" + revision if revision else "")
    root = f"images/{day[:4]}/{day[5:7]}/{stem}-{c['suffix']}"
    guard(path(receipt["manifest_url"]) == f"manifests/{stem}.json")
    guard(path(receipt["image_url"]) == root + ".png")
    guard(path(receipt["original_url"]) == root + "-original.png")
    m = parse(get(receipt["manifest_url"]))
    guard("verified" not in m and "manifest_url" not in m and "test_id" not in m)
    guard(dict(m, manifest_url=receipt["manifest_url"], verified=True) == receipt)
    guard(m.get("revision_id", "") == revision and m["format_contract"] == c["id"])
    raw, display = get(m["original_url"]), get(m["image_url"])
    guard(sha(raw) == m["original_sha256"] and sha(display) == m["display_sha256"])
    for content in (raw, display):
        with Image.open(io.BytesIO(content)) as im:
            guard(im.format == "PNG" and im.n_frames == 1 and im.width * im.height <= 8388608)
            im.verify()
    validate_manifest(day, m, display, layout)
    expected, meta = derive(raw, layout, LANDSCAPE_POLICY)
    guard(all(m.get(k) == v for k, v in meta.items()))
    with Image.open(io.BytesIO(display)) as im, Image.open(io.BytesIO(expected)) as reference:
        guard(im.mode == "L" and im.size == reference.size and im.tobytes() == reference.tobytes())
        low, high = im.getextrema()
        guard(low < high and low < 253)
    return m


def projection(day, request, ledger, pointer, daily_receipt, revision_receipt, get, sequence):
    validate_public_request(request)
    guard(request["date"] == day and type(sequence) is int and sequence > 0)
    daily = ledger[day]
    guard(daily["fingerprint"] == sha(json.dumps(request, sort_keys=True).encode()))
    guard(isinstance(pointer, dict) and "revision_id" in pointer)
    rid = pointer["revision_id"]
    guard(rid is None or (isinstance(rid, str) and len(rid) <= 40 and
                          re.fullmatch("[a-z0-9]+(?:-[a-z0-9]+)*", rid)))
    others = {k for k in ledger if k.startswith(day + ":revision:")}
    guard(all(ledger[k]["state"] == "complete" for k in others))
    guard(bool(rid) == (revision_receipt is not None))
    guard(rid or not others)

    def verified(entry, receipt, revision=""):
        guard(entry["date"] == day and entry["state"] == "complete" and entry["manifest"] == receipt)
        result = entry["result"]
        guard(result["sha256"] == receipt["original_sha256"])
        guard(result["archived_original_url"] == receipt["original_url"])
        guard(all(result[k] == receipt[k] for k in
                  ("layout", "format_contract", "width", "height", "original_width", "original_height")))
        return asset(day, request["layout"], receipt, get, revision)

    m = verified(daily, daily_receipt)
    selected = daily_receipt
    if rid:
        guard(day + ":revision:" + rid in others)
        entry = ledger[day + ":revision:" + rid]
        rev = entry["revision"]
        guard(rev["id"] == rid and rev["approval_reference"].strip())
        guard(entry["result"]["revision"] == rev)
        guard(rev["supersedes_manifest_url"] == daily_receipt["manifest_url"])
        selected = revision_receipt
        m = verified(entry, selected, rid)
        guard(m["supersedes_manifest_url"] == daily_receipt["manifest_url"])
    guard(make_pointer(day, selected["manifest_url"], m, approved_revision=bool(rid),
                       approval_reference=pointer.get("approval_reference", "")) == pointer)
    # Fixed-width tuple. No prompts, approvals, private state, original URL or run logs.
    return ["mb1", day, sequence, rid or "", m["image_url"], m["width"], m["height"],
            m["display_sha256"], selected["manifest_url"]]


def git(*args):
    return subprocess.check_output(["git", *args], stderr=subprocess.PIPE).decode().strip()


def api(endpoint, log=False):
    # gh follows the short-lived Actions log redirect. Public art GETs never follow redirects.
    data = subprocess.check_output(["gh", "api", f"repos/{REPO}/actions/{endpoint}"],
                                   stderr=subprocess.PIPE, timeout=30)
    return data.decode("utf-8-sig") if log else parse(data)


def run_receipt(run_id, day, revision=False):
    guard(re.fullmatch("[1-9][0-9]{0,19}", run_id))
    run = api("runs/" + run_id)
    flow = "generate-revision" if revision else "generate-daily"
    guard(run["repository"]["full_name"] == run["head_repository"]["full_name"] == REPO)
    guard(run["actor"]["login"] == run["triggering_actor"]["login"] == "nerdflu")
    guard(str(run["id"]) == run_id and run["run_attempt"] == 1 and run["head_branch"] == "main")
    guard(run["event"] == ("workflow_dispatch" if revision else "push"))
    guard(run["path"] == f".github/workflows/{flow}.yml")
    guard(run["status"] == "completed" and run["conclusion"] == "success")
    guard(datetime.fromisoformat(run["created_at"]).astimezone(ZONE).date().isoformat() == day)
    head = run["head_sha"]
    guard(re.fullmatch("[0-9a-f]{40}", head))
    git("merge-base", "--is-ancestor", head, "HEAD")
    if not revision:
        name = f"requests/{day}.json"
        guard(len(git("rev-list", "--parents", "-1", head).split()) == 2)
        guard(git("diff", "--name-status", head + "^", head) == "A\t" + name)
        guard(git("log", "--format=%H", "--", name) == head)
        guard(git("show", head + ":" + name) == Path(name).read_text().strip())
        matches = api(f"workflows/{flow}.yml/runs?event=push&head_sha={head}&branch=main")
        guard(matches["total_count"] == 1 and matches["workflow_runs"][0]["id"] == run["id"])
    jobs = api("runs/" + run_id + "/attempts/1/jobs")
    guard(jobs["total_count"] == 1)
    job, = jobs["jobs"]
    guard(job["head_sha"] == head and job["run_id"] == run["id"] and job["name"] == "generate")
    guard(job["conclusion"] == "success")
    step = ("Generate one approved replacement and verify archive" if revision
            else "Generate and verify public archive")
    guard([s["conclusion"] for s in job["steps"] if s["name"] == step] == ["success"])
    receipts = []
    for line in api(f"jobs/{int(job['id'])}/logs", log=True).splitlines():
        line = re.sub(r"^\d{4}-\d\d-\d\dT\S+Z\s+", "", line).strip()
        if line.startswith("{") and '"display_sha256"' in line:
            receipts.append(parse(line))
    receipt, = receipts
    guard(receipt["date"] == day and receipt["verified"] is True)
    return receipt


def today():
    return datetime.now(ZONE).date().isoformat()


def publish():
    guard(os.environ["GITHUB_REPOSITORY"] == REPO and os.environ["GITHUB_REF"] == MAIN)
    guard(os.environ["GITHUB_RUN_ATTEMPT"] == "1" and os.environ["GITHUB_ACTIONS"] == "true")
    day = today()
    base = git("rev-parse", "HEAD")
    req = Path(f"requests/{day}.json")
    pointer = Path(f"manifests/current/{day}.json")
    target = Path(f"delivery/{day}.json")
    paths = [req, Path(LEDGER), pointer]
    guard(not any(p.is_symlink() for p in paths + [target]))
    snapshot = [p.read_bytes() for p in paths]
    request, ledger, selection = map(parse, snapshot)
    daily_id, revision_id = os.environ["DAILY_RUN"], os.environ.get("REVISION_RUN", "")
    daily = run_receipt(daily_id, day)
    revision = run_receipt(revision_id, day, True) if revision_id else None
    history = git("log", "--first-parent", "--format=%H", "--", str(pointer)).splitlines()
    ids = [parse(git("show", f"{commit}:{pointer}"))["revision_id"] for commit in reversed(history)]
    guard(ids and ids[0] is None and len(set(ids)) == len(ids) and ids[-1] == selection["revision_id"])
    record = projection(day, request, ledger, selection, daily, revision, public, len(ids))
    if target.exists():
        prior = parse(target.read_bytes())
        if prior == record:
            print("Already verified")
            return
        guard(len(prior) == 9 and prior[:2] == ["mb1", day] and 0 < prior[2] < record[2])
        guard((ids[prior[2]-1] or "") == prior[3] and record[3])
    guard(snapshot == [p.read_bytes() for p in paths] and today() == day)
    guard(git("ls-remote", "origin", MAIN).split()[0] == base)
    target.write_text(json.dumps(record, separators=(",", ":")) + "\n")
    git("add", "--", str(target))
    guard(git("diff", "--cached", "--name-only") == str(target))
    git("-c", "user.name=github-actions[bot]", "-c",
        "user.email=41898282+github-actions[bot]@users.noreply.github.com",
        "commit", "-m", "Publish verified display record " + day)
    guard(today() == day)
    git("push", "origin", "HEAD:" + MAIN)  # only a fast-forward, never force
    guard(git("ls-remote", "origin", MAIN).split()[0] == git("rev-parse", "HEAD"))
    print("Verified display record committed for", day)


if __name__ == "__main__":
    try:
        publish()
    except Exception as exc:
        # Do not emit raw API errors, signed URLs, approval data or log bodies.
        import traceback
        frame = traceback.extract_tb(exc.__traceback__)[-1]
        sys.exit(f"Stopped: {type(exc).__name__} in {frame.name} line {frame.lineno}. Inspect only.")
