#!/usr/bin/env python3
"""Exercise real reflink files, catalog handoff, unlink, CoW and refault.

Operates only on a fresh owned subdirectory. Native is an actual file-mmap
control, not SnapWeave or KVM validation. Device uses the loaded module.
No cache drops, policy changes, service changes, or preexisting-file deletion.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import queue
import subprocess
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "code"))
from lineage_catalog import Catalog, CatalogBusy, RestoreUnavailable
from lineage_catalog.mapping import Mapping


def delete_worker(root, target, result_queue):
    try:
        result_queue.put({"result": Catalog(root).delete(target, remove_original=True, lease_timeout=15)})
    except BaseException as error:
        result_queue.put({"error": repr(error)})
        raise


def interrupted_restore(root, target, ready):
    with Catalog(root).acquire(target) as ticket:
        ready.send(ticket.token)
        ready.close()
        os._exit(0)  # A real admission-owner crash, not a mocked API response.


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture-root", type=Path, required=True)
    parser.add_argument("--output-root", type=Path, default=ROOT / "results/catalog-lifecycle")
    parser.add_argument("--backend", choices=("native", "device"), default="native")
    parser.add_argument("--mib", type=int, default=8)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    if not args.execute:
        print("No changes. --execute creates only fresh owned fixtures and exercises deletion.")
        return
    if not 4 <= args.mib <= 64:
        parser.error("--mib must be 4..64")
    if args.backend == "device" and not os.access("/dev/snapweave", os.R_OK | os.W_OK):
        parser.error("device validation requires access to /dev/snapweave; use sudo")
    args.fixture_root = args.fixture_root.resolve(strict=True)
    token = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    work = args.output_root.resolve() / token
    fixture = args.fixture_root / ("lineage-lifecycle-" + token)
    work.mkdir(parents=True)
    fixture.mkdir()
    result = {"format": "catalog-lifecycle/v1", "backend": args.backend,
              "is_kvm": False, "kernel": os.uname().release, "fixture": str(fixture),
              "checks": [], "status": "RUNNING", "owns_only_created_files": True}
    result["filesystem"] = subprocess.check_output(
        ["findmnt", "-n", "-o", "FSTYPE", "-T", str(fixture)], text=True).strip()
    if result["filesystem"] != "xfs":
        raise RuntimeError("validation requires real XFS reflink, not copied-content substitutes")
    output = work / "result.json"
    views, held_fd, worker = [], None, None
    ctx = multiprocessing.get_context("spawn")

    def save():
        output.write_text(json.dumps(result, indent=2) + "\n")

    def check(name, condition, **details):
        row = {"name": name, "pass": bool(condition), **details}
        result["checks"].append(row)
        save()
        print(("PASS: " if condition else "FAIL: ") + name, flush=True)
        if not condition:
            raise AssertionError(name)

    def expected(data):
        return hashlib.sha256(data).hexdigest()

    def verify(name, view, content):
        check(name, expected(view.read()) == expected(content), sha256=expected(content))

    def restore(catalog, target):
        with catalog.acquire(target) as ticket:
            view = Mapping(ticket, args.backend)
        views.append(view)
        return view

    def clone(source, destination, page, value):
        subprocess.run(["cp", "--reflink=always", "--", str(source), str(destination)], check=True)
        destination.chmod(0o600)
        fd = os.open(destination, os.O_RDWR)
        try:
            os.pwrite(fd, bytes([value]) * 4096, page * 4096)
            os.fsync(fd)
        finally:
            os.close(fd)
        destination.chmod(0o444)

    def block_cow(data, page, value):
        answer = bytearray(data)
        answer[page * 4096:(page + 1) * 4096] = bytes([value]) * 4096
        return answer

    try:
        save()
        files = {name: fixture / (name + ".ram") for name in ("a", "b", "c", "d", "e", "q", "r")}
        a = bytearray(b"".join(bytes([n % 251]) * 4096 for n in range(args.mib * 256)))
        with files["a"].open("xb") as stream:
            stream.write(a)
            stream.flush()
            os.fsync(stream.fileno())
        files["a"].chmod(0o444)
        clone(files["a"], files["b"], 1, 252)
        b = block_cow(a, 1, 252)
        clone(files["b"], files["c"], 2, 253)
        c = block_cow(b, 2, 253)
        clone(files["a"], files["d"], 3, 254)
        d = block_cow(a, 3, 254)
        clone(files["a"], files["e"], 4, 255)
        catalog = Catalog(fixture / "catalog")
        for name, parent in (("a", None), ("b", "a"), ("c", "b"), ("d", "a"), ("e", None)):
            catalog.register(name, files[name], parent=parent)
        began = time.monotonic()
        # B-first deliberately also gives B non-descendant consumers. This is
        # actual FIEMAP provenance, not an assumption that ancestry means equality.
        catalog.build_cohort(["b", "a", "c", "d"])
        result["build_cohort_seconds"] = time.monotonic() - began
        result["before"] = catalog.inspect()
        b_source = next(s for s in result["before"]["sources"] if s["owner"] == "b")
        dependents = {r["target"] for r in result["before"]["dependencies"] if r["source"] == b_source["id"]}
        check("actual-b-source-has-descendant-and-sibling-consumers", {"b", "c", "d"} <= dependents,
              dependents=sorted(dependents))
        va, vb, vc = (restore(catalog, name) for name in ("a", "b", "c"))
        verify("a-before-delete", va, a)
        verify("b-before-delete", vb, b)
        verify("c-before-delete", vc, c)
        held_fd = os.open(b_source["path"], os.O_RDONLY)
        e_generation = catalog._snapshot("e")["generation"]

        result_queue = ctx.Queue()
        with catalog.acquire("c") as pending:
            old_generation = pending.generation
            worker = ctx.Process(target=delete_worker, args=(str(catalog.root), "b", result_queue))
            worker.start()
            deadline = time.monotonic() + 12
            while catalog._snapshot("c")["generation"] == old_generation:
                if not worker.is_alive() or time.monotonic() >= deadline:
                    raise RuntimeError("delete did not publish replacement while old admission was held")
                time.sleep(.02)
            check("old-admission-delays-unlink", Path(b_source["path"]).exists() and files["b"].exists())
            rejected = False
            try:
                with catalog.acquire("b"):
                    pass
            except RestoreUnavailable:
                rejected = True
            check("retiring-target-rejects-new-admission", rejected)
            vn = restore(catalog, "c")
            verify("new-generation-restores-while-delete-waits-for-old-lease", vn, c)
            check("new-restore-uses-replacement-generation", vn.generation > old_generation)
        try:
            deleted = result_queue.get(timeout=20)
        except queue.Empty:
            raise RuntimeError("delete worker did not complete") from None
        worker.join(timeout=5)
        if worker.is_alive() or worker.exitcode != 0 or "error" in deleted:
            raise RuntimeError("delete failed: " + repr(deleted))
        result["delete_b"] = deleted["result"]
        check("both-original-and-catalog-source-names-unlinked",
              not files["b"].exists() and not Path(b_source["path"]).exists())
        check("old-inode-still-live-with-zero-links", os.fstat(held_fd).st_nlink == 0)
        for name, view, content in (("a", va, a), ("b", vb, b), ("c", vc, c)):
            view.discard()
            verify(name + "-refault-after-source-unlink", view, content)
        vb.write(17 * 4096, bytes([187]) * 4096)
        verify("private-cow-after-unlink", vb, block_cow(b, 17, 187))
        verify("sibling-unmodified-after-cow", vc, c)
        check("unlinked-source-content-unchanged", expected(os.pread(held_fd, len(b), 0)) == expected(b))
        with catalog.acquire("c") as ticket:
            check("new-generation-has-no-deleted-source", b_source["path"] not in
                  {s["path"] for s in ticket.manifest["sources"]})
        check("unaffected-manifest-generation-unchanged", catalog._snapshot("e")["generation"] == e_generation)
        check("history-tombstone-retains-c-parent", catalog._snapshot("c")["parent"] == "b"
              and catalog._snapshot("b")["state"] == "DELETED")
        stale = next(s["plan"] for s in result["before"]["snapshots"] if s["id"] == "c")
        rejected = False
        try:
            catalog.publish("c", json.loads(stale))
        except RestoreUnavailable:
            rejected = True
        check("stale-publication-cannot-resurrect-deleted-dependency", rejected)

        # A durable interrupted admission prevents premature unlink even after
        # its owner has exited. Restarting the catalog does not erase the veto.
        clone(files["c"], files["q"], 5, 185)
        clone(files["q"], files["r"], 6, 186)
        catalog.register("q", files["q"], parent="c")
        catalog.register("r", files["r"], parent="q")
        catalog.build_cohort(["q", "r"])
        receive, send = ctx.Pipe(duplex=False)
        crash = ctx.Process(target=interrupted_restore, args=(str(catalog.root), "r", send))
        crash.start()
        send.close()
        if not receive.poll(10):
            raise RuntimeError("interrupted restore did not acquire its lease")
        orphan_token = receive.recv()
        receive.close()
        crash.join(timeout=10)
        if crash.is_alive() or crash.exitcode != 0:
            raise RuntimeError("interrupted restore fixture did not exit")
        restarted = Catalog(catalog.root)
        timed_out = False
        try:
            restarted.delete("q", remove_original=True, lease_timeout=.1)
        except CatalogBusy:
            timed_out = True
        check("crashed-admission-keeps-deletion-fail-closed-after-restart", timed_out and files["q"].exists())
        other_rejected = False
        try:
            restarted.delete("e", remove_original=True, lease_timeout=.1)
        except CatalogBusy:
            other_rejected = True
        check("pending-delete-serialisation-survives-process-restart",
              other_rejected and files["e"].exists() and restarted._snapshot("e")["state"] == "AVAILABLE")
        # This child made only a local acquire: join proves no remote create
        # exists. Do not apply this inference to an uncertain Cube RPC.
        restarted.reconcile_restore(orphan_token, no_inflight_confirmed=True)
        result["delete_q_after_recovery"] = restarted.delete("q", remove_original=True)
        check("delete-resumes-after-confirmed-reconciliation", not files["q"].exists())
        vr = restore(restarted, "r")
        verify("descendant-restores-after-resumed-delete", vr,
               block_cow(block_cow(c, 5, 185), 6, 186))
        result["after"] = restarted.inspect()
        check("no-restore-admission-leaks", not result["after"]["leases"])
        result["status"] = "PASS"
    except BaseException as error:
        result["status"], result["error"] = "FAIL", repr(error)
        raise
    finally:
        for view in views:
            view.close()
        if held_fd is not None:
            os.close(held_fd)
        if worker is not None and worker.is_alive():
            # Only the child created by this invocation, never an existing VM.
            worker.terminate()
            worker.join(timeout=5)
            result["status"] = "FAIL_DELETE_WORKER_REMAINED"
        result["fixture_retained_for_audit"] = True
        result["module_refcnt_after"] = (Path("/sys/module/snapweave/refcnt").read_text().strip()
                                          if Path("/sys/module/snapweave/refcnt").exists() else None)
        save()
        print("JSON: " + str(output), flush=True)


if __name__ == "__main__":
    main()
