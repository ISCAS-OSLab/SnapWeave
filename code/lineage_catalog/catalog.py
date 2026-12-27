# SPDX-License-Identifier: Apache-2.0
"""Persistent source dependencies, immutable manifests, and deletion handoff.

All mutations must use this catalog. Source contents must remain immutable.
The catalog owns hard links, not copies, to independently complete RAM files.
No kernel policy, existing snapshot, or service is changed by construction.
"""
from __future__ import annotations

from contextlib import contextmanager
import copy
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid


ROOT = Path(__file__).resolve().parents[2]
BUILDER_DIR = ROOT / "builder"
_IMPORT_LOCK = threading.Lock()


class CatalogBusy(RuntimeError):
    pass


class RestoreUnavailable(RuntimeError):
    pass


def builder_module():
    name = "lineage_catalog_manifest_builder"
    with _IMPORT_LOCK:
        if name not in sys.modules:
            spec = importlib.util.spec_from_file_location(name, BUILDER_DIR / "build_manifest.py")
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            try:
                spec.loader.exec_module(module)
            except BaseException:
                del sys.modules[name]
                raise
    return sys.modules[name]


def fingerprint(fd):
    item = os.fstat(fd)
    if not stat.S_ISREG(item.st_mode):
        raise ValueError("source must be a regular file")
    # Link/unlink changes ctime and nlink without changing the file object.
    return [item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns]


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class RestoreTicket:
    def __init__(self, catalog, token, target, generation, path, sources):
        self.catalog, self.token = catalog, token
        self.target, self.generation, self.path = target, generation, Path(path)
        self.sources, self.fds = sources, []
        self.uncertain = False

    def open_sources(self):
        for source in self.sources:
            fd = os.open(source["path"], os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            self.fds.append(fd)
            if fingerprint(fd) != json.loads(source["identity"]):
                raise RuntimeError("source object changed: " + source["id"])

    def mark_uncertain(self):
        # A failed/timeout remote RPC may still be opening its sources. Keep a
        # durable veto until the platform operation has been reconciled.
        self.uncertain = True
        with self.catalog._transaction() as db:
            db.execute("UPDATE leases SET uncertain=1 WHERE id=?", (self.token,))

    def close(self):
        for fd in self.fds:
            os.close(fd)
        self.fds = []
        if not self.uncertain:
            with self.catalog._transaction() as db:
                db.execute("DELETE FROM leases WHERE id=?", (self.token,))


class Catalog:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        for name in ("sources", "generations"):
            (self.root / name).mkdir(exist_ok=True)
        with self._connection() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS snapshots(
                    id TEXT PRIMARY KEY, parent TEXT, state TEXT NOT NULL,
                    own_source TEXT NOT NULL, regions TEXT NOT NULL,
                    generation INTEGER NOT NULL DEFAULT 0, manifest TEXT, plan TEXT);
                CREATE TABLE IF NOT EXISTS sources(
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, path TEXT NOT NULL UNIQUE,
                    original TEXT NOT NULL, identity TEXT NOT NULL, state TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS dependencies(
                    source TEXT NOT NULL, target TEXT NOT NULL,
                    generation INTEGER NOT NULL, PRIMARY KEY(source,target));
                CREATE TABLE IF NOT EXISTS leases(
                    id TEXT PRIMARY KEY, target TEXT NOT NULL, generation INTEGER NOT NULL,
                    pid INTEGER NOT NULL, created REAL NOT NULL, uncertain INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS lease_sources(
                    lease TEXT NOT NULL REFERENCES leases(id) ON DELETE CASCADE,
                    source TEXT NOT NULL, PRIMARY KEY(lease,source));
                CREATE TABLE IF NOT EXISTS deletions(
                    target TEXT PRIMARY KEY, phase TEXT NOT NULL, remove_original INTEGER NOT NULL,
                    platform_delete INTEGER NOT NULL DEFAULT 0);
            """)
            if "platform_delete" not in {r["name"] for r in db.execute("PRAGMA table_info(deletions)")}:
                db.execute("ALTER TABLE deletions ADD COLUMN platform_delete INTEGER NOT NULL DEFAULT 0")

    def _open_connection(self):
        db = sqlite3.connect(self.root / "catalog.sqlite", timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=FULL")
        return db

    @contextmanager
    def _connection(self):
        db = self._open_connection()
        try:
            yield db
        finally:
            db.close()

    @contextmanager
    def _transaction(self):
        db = self._open_connection()
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @contextmanager
    def _mutation(self):
        # Serializes publication/deletion, never the long-lived mappings.
        with (self.root / "mutation.lock").open("a+b") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            yield

    def _snapshot(self, target):
        with self._connection() as db:
            row = db.execute("SELECT * FROM snapshots WHERE id=?", (target,)).fetchone()
        if row is None:
            raise KeyError(target)
        return dict(row)

    def register(self, target, memory_file=None, *, parent=None, regions=None):
        """Register a complete immutable image; retain a same-filesystem link."""
        source_id = uuid.uuid4().hex
        if memory_file is None:
            memory_file = builder_module().snapshot_memory_file(target)
        original = Path(memory_file).absolute()
        source_path = self.root / "sources" / (source_id + ".ram")
        with self._mutation():
            fd = os.open(original, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                identity = fingerprint(fd)
                if identity[2] <= 0 or identity[2] % 4096:
                    raise ValueError("RAM file must be nonempty and page aligned")
                if regions is None:
                    regions = builder_module().cube_saved_regions(identity[2], 3072, 1024)
                cursor, gpa_end = 0, 0
                for region in regions:
                    if (region["file_offset"] != cursor or region["gpa"] < gpa_end
                            or region["length"] <= 0
                            or any(region[k] % 4096 for k in ("gpa", "length", "file_offset"))):
                        raise ValueError("regions must cover the packed file without overlap")
                    cursor += region["length"]
                    gpa_end = region["gpa"] + region["length"]
                if cursor != identity[2]:
                    raise ValueError("regions do not cover the RAM file")
                os.fsync(fd)
                os.link(original, source_path, follow_symlinks=False)
                check = os.open(source_path, os.O_RDONLY | os.O_NOFOLLOW)
                try:
                    if fingerprint(check) != identity:
                        raise RuntimeError("source changed during registration")
                finally:
                    os.close(check)
                sync_dir(source_path.parent)
                with self._transaction() as db:
                    if parent is not None and not db.execute(
                            "SELECT 1 FROM snapshots WHERE id=?", (parent,)).fetchone():
                        raise KeyError(parent)
                    db.execute("INSERT INTO sources VALUES(?,?,?,?,?,?)", (
                        source_id, target, str(source_path), str(original), json.dumps(identity), "AVAILABLE"))
                    db.execute("INSERT INTO snapshots(id,parent,state,own_source,regions) VALUES(?,?,?,?,?)", (
                        target, parent, "AVAILABLE", source_id, json.dumps(regions)))
            except BaseException:
                source_path.unlink(missing_ok=True)
                raise
            finally:
                os.close(fd)
            own = {"format": "reflink-folio/v1", "mapping_mode": "reflink-folio",
                   "sources": [{"path": str(source_path)}], "overlays": [],
                   "regions": [{"gpa": r["gpa"], "length": r["length"],
                                "default": {"source": 0, "source_offset": r["file_offset"]}}
                               for r in regions]}
            self._publish(target, own)
        return source_id

    def _normalise(self, target, manifest):
        """Own-file defaults; prune unused source-table entries and repack IDs."""
        snapshot = self._snapshot(target)
        regions = json.loads(snapshot["regions"])
        with self._connection() as db:
            sources = {row["path"]: dict(row) for row in db.execute("SELECT * FROM sources")}
            own = dict(db.execute("SELECT * FROM sources WHERE id=?", (snapshot["own_source"],)).fetchone())
        incoming = [sources[str(Path(s["path"]).resolve())] for s in manifest["sources"]]
        if [(r["gpa"], r["length"]) for r in manifest["regions"]] != [
                (r["gpa"], r["length"]) for r in regions]:
            raise ValueError("manifest RAM regions differ from registered target")
        plan = {k: copy.deepcopy(v) for k, v in manifest.items()
                if k not in ("sources", "regions", "overlays", "extents", "default", "analysis_file")}
        # Cached sealed contexts can retain source references after VM exit.
        # Keep the lifecycle baseline uncached, without changing global policy.
        plan["cache_layout"] = False
        plan["sources"], plan["regions"], plan["overlays"] = [{"path": own["path"]}], [], []
        ids = [own["id"]]
        for input_region, region in zip(manifest["regions"], regions):
            plan["regions"].append({"gpa": region["gpa"], "length": region["length"],
                                    "default": {"source": 0, "source_offset": region["file_offset"]}})
            for lo, hi, offset, source in builder_module().complete_native_runs(manifest, input_region):
                obj = incoming[source]
                if obj["id"] == own["id"] and offset == region["file_offset"] + lo:
                    continue
                if obj["id"] not in ids:
                    ids.append(obj["id"])
                    plan["sources"].append({"path": obj["path"]})
                plan["overlays"].append({"gpa": region["gpa"] + lo, "length": hi - lo,
                                         "source": ids.index(obj["id"]), "source_offset": offset})
        plan["overlays"] = builder_module().merge_overlays(plan["overlays"])
        return snapshot, plan, ids

    def _publish(self, target, manifest):
        snapshot, plan, ids = self._normalise(target, manifest)
        generation = snapshot["generation"] + 1
        directory = self.root / "generations" / uuid.uuid4().hex
        directory.mkdir()
        path = directory / "manifest.json"
        plan["catalog_generation"], plan["catalog_target"] = generation, target
        builder_module().write_manifest(path, plan)
        for child in directory.iterdir():
            with child.open("rb") as stream:
                os.fsync(stream.fileno())
        sync_dir(directory)
        sync_dir(directory.parent)
        with self._transaction() as db:
            current = db.execute("SELECT state,generation FROM snapshots WHERE id=?", (target,)).fetchone()
            if current["state"] != "AVAILABLE" or current["generation"] != snapshot["generation"]:
                raise RestoreUnavailable("target changed before publication")
            for source in ids:
                if db.execute("SELECT state FROM sources WHERE id=?", (source,)).fetchone()[0] != "AVAILABLE":
                    raise RestoreUnavailable("source retired before publication")
            db.execute("UPDATE snapshots SET generation=?,manifest=?,plan=? WHERE id=?", (
                generation, str(path), json.dumps(plan), target))
            db.execute("DELETE FROM dependencies WHERE target=?", (target,))
            db.executemany("INSERT INTO dependencies VALUES(?,?,?)", [(s, target, generation) for s in ids])
        return path

    def publish(self, target, manifest):
        with self._mutation():
            return self._publish(target, manifest)

    def build_cohort(self, targets):
        """Use the existing C++ FIEMAP builder, not content hashes or ancestry."""
        with self._mutation():
            snapshots = [self._snapshot(t) for t in targets]
            if len(targets) < 2 or len(set(targets)) != len(targets):
                raise ValueError("cohort needs at least two distinct snapshots")
            with self._connection() as db:
                paths = [db.execute("SELECT path FROM sources WHERE id=?", (s["own_source"],)).fetchone()[0]
                         for s in snapshots]
            with tempfile.TemporaryDirectory(prefix="catalog-builder-") as temp:
                command = [str(builder_module().manifest_builder_binary()), "--stdout", "--index-dir", temp,
                           "--lookup-layout", builder_module().selected_lookup_layout(),
                           "--low-memory-mib", "3072", "--mmio-gap-mib", "1024"]
                for path in paths:
                    command += ["--memory-file", path]
                answer = subprocess.run(command, check=True, text=True, capture_output=True, timeout=300)
                output = json.loads(answer.stdout)
                if len(output["manifests"]) != len(targets):
                    raise RuntimeError("builder returned wrong manifest count")
                return {target: str(self._publish(target, plan))
                        for target, plan in zip(targets, output["manifests"])}

    @contextmanager
    def acquire(self, target):
        token = uuid.uuid4().hex
        with self._transaction() as db:
            snapshot = db.execute("SELECT * FROM snapshots WHERE id=?", (target,)).fetchone()
            if snapshot is None or snapshot["state"] != "AVAILABLE" or not snapshot["manifest"]:
                raise RestoreUnavailable("target is not available: " + target)
            sources = [dict(row) for row in db.execute("""SELECT s.* FROM sources s
                JOIN dependencies d ON s.id=d.source WHERE d.target=? ORDER BY s.id""", (target,))]
            if not sources or any(s["state"] != "AVAILABLE" for s in sources):
                raise RestoreUnavailable("manifest sources are retiring; retry after replacement")
            db.execute("INSERT INTO leases(id,target,generation,pid,created) VALUES(?,?,?,?,?)", (
                token, target, snapshot["generation"], os.getpid(), time.time()))
            db.executemany("INSERT INTO lease_sources VALUES(?,?)", [(token, s["id"]) for s in sources])
            ticket = RestoreTicket(self, token, target, snapshot["generation"], snapshot["manifest"], sources)
        try:
            ticket.open_sources()
            # Order FDs exactly as the immutable runtime descriptor, not SQL order.
            by_path = {s["path"]: fd for s, fd in zip(ticket.sources, ticket.fds)}
            ticket.manifest = json.loads(ticket.path.read_text())
            ticket.ordered_fds = [by_path[s["path"]] for s in ticket.manifest["sources"]]
            yield ticket
        finally:
            ticket.close()

    def create_sandbox(self, target, *, sandbox_class=None, **kwargs):
        """Managed Cube create; the lease covers the synchronous VMM handoff."""
        if sandbox_class is None:
            from cubesandbox import Sandbox
            sandbox_class = Sandbox
        metadata = dict(kwargs.pop("metadata", {}))
        if "cube.vm.snapshot.lineage_manifest_url" in metadata or "template" in kwargs:
            raise ValueError("catalog selects template and immutable manifest")
        with self.acquire(target) as ticket:
            metadata["cube.vm.snapshot.lineage_manifest_url"] = str(ticket.path)
            metadata["lineage.catalog.generation"] = str(ticket.generation)
            metadata["lineage.catalog.lease"] = ticket.token
            try:
                return sandbox_class.create(template=target, metadata=metadata, **kwargs)
            except BaseException:
                ticket.mark_uncertain()
                raise

    def reconcile_restore(self, token, *, no_inflight_confirmed=False):
        """Release a crashed/uncertain admission only after external confirmation.

        For a Cube RPC, process death or elapsed time is NOT confirmation:
        the server may still be starting its VMM. The caller must reconcile
        the tagged operation with the platform before invoking this method.
        """
        if not no_inflight_confirmed:
            raise ValueError("positive confirmation of no pending source acquisition is required")
        with self._transaction() as db:
            db.execute("DELETE FROM leases WHERE id=?", (token,))

    def delete(self, target, *, remove_original=False, remove_snapshot=None, lease_timeout=30):
        """Retire, replace only affected manifests, drain admissions, then unlink.

        remove_original explicitly permits unlinking the registered input RAM
        name. Cube callers pass an idempotent remove_snapshot callback instead.
        A timeout retains RETIRING state and all source links; retry resumes.
        """
        with self._mutation():
            snapshot = self._snapshot(target)
            if snapshot["state"] == "DELETED":
                return {"target": target, "status": "DELETED", "already_deleted": True}
            with self._transaction() as db:
                other = db.execute("SELECT target FROM deletions WHERE phase!='DONE' AND target!=? LIMIT 1",
                                   (target,)).fetchone()
                if other:
                    raise CatalogBusy("resume pending deletion first: " + other[0])
                existing = db.execute("SELECT * FROM deletions WHERE target=?", (target,)).fetchone()
                if existing and bool(existing["remove_original"]) != remove_original:
                    raise ValueError("cannot change deletion ownership on retry")
                if existing and bool(existing["platform_delete"]) != (remove_snapshot is not None):
                    raise ValueError("cannot omit or add the platform-delete step on retry")
                db.execute("""INSERT OR IGNORE INTO deletions
                    (target,phase,remove_original,platform_delete) VALUES(?,?,?,?)""", (
                        target, "RETIRING", int(remove_original), int(remove_snapshot is not None)))
                db.execute("UPDATE snapshots SET state='RETIRING' WHERE id=?", (target,))
                db.execute("UPDATE sources SET state='RETIRING' WHERE owner=?", (target,))
                retired = {row[0] for row in db.execute("SELECT id FROM sources WHERE owner=?", (target,))}
                affected = [row[0] for row in db.execute("""SELECT DISTINCT d.target FROM dependencies d
                    JOIN sources s ON d.source=s.id WHERE s.owner=? AND d.target!=?""", (target, target))]
                db.execute("DELETE FROM dependencies WHERE target=?", (target,))
            changed = []
            for dependent in affected:
                old = self._snapshot(dependent)
                plan = json.loads(old["plan"])
                with self._connection() as db:
                    path_to_id = dict(db.execute("SELECT path,id FROM sources"))
                removed = {i for i, s in enumerate(plan["sources"]) if path_to_id[s["path"]] in retired}
                # Normalised plans always default to the target's own file.
                # Removing a retired override exposes those identical target bytes.
                plan["overlays"] = [o for o in plan["overlays"] if o["source"] not in removed]
                for region in plan["regions"]:
                    region.pop("lookup_index", None)
                    region.pop("native_run_index", None)
                path = self._publish(dependent, plan)
                changed.append({"target": dependent, "old_generation": old["generation"],
                                "new_generation": old["generation"] + 1, "manifest": str(path)})
            deadline = time.monotonic() + lease_timeout
            while True:
                with self._connection() as db:
                    leases = [dict(row) for row in db.execute("""SELECT DISTINCT l.* FROM leases l
                        JOIN lease_sources r ON l.id=r.lease JOIN sources s ON s.id=r.source
                        WHERE s.owner=?""", (target,))]
                if not leases:
                    break
                if time.monotonic() >= deadline:
                    raise CatalogBusy("source retained for restore leases: " + json.dumps(leases))
                time.sleep(.02)
            with self._transaction() as db:
                if db.execute("""SELECT 1 FROM dependencies d JOIN sources s ON d.source=s.id
                                 WHERE s.owner=? LIMIT 1""", (target,)).fetchone():
                    raise RuntimeError("retired source still has current dependencies")
                db.execute("UPDATE deletions SET phase='UNLINKING' WHERE target=?", (target,))
                rows = [dict(r) for r in db.execute("SELECT * FROM sources WHERE owner=?", (target,))]
            if remove_snapshot is not None:
                remove_snapshot(target)
            for source in rows:
                paths = [source["path"]]
                if remove_original:
                    paths.insert(0, source["original"])
                for path in paths:
                    try:
                        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
                    except FileNotFoundError:
                        continue  # Idempotent recovery after a completed unlink.
                    try:
                        if fingerprint(fd) != json.loads(source["identity"]):
                            raise RuntimeError("refusing to unlink replaced source: " + path)
                        os.unlink(path)
                        sync_dir(Path(path).parent)
                    finally:
                        os.close(fd)
            with self._transaction() as db:
                db.execute("UPDATE sources SET state='UNLINKED' WHERE owner=?", (target,))
                db.execute("UPDATE snapshots SET state='DELETED',manifest=NULL,plan=NULL WHERE id=?", (target,))
                db.execute("UPDATE deletions SET phase='DONE' WHERE target=?", (target,))
            return {"target": target, "status": "DELETED", "changed": changed,
                    "source_objects": sorted(retired)}

    def inspect(self):
        with self._connection() as db:
            return {name: [dict(r) for r in db.execute("SELECT * FROM " + name)]
                    for name in ("snapshots", "sources", "dependencies", "leases", "deletions")}
