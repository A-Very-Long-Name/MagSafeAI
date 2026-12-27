"""macOS data-change notices for open logs and SQLite WAL files.

FSEvents covers file creation and directory changes, but can coalesce writes
until a file closes. A small nested kqueue notifies the main selector on the
first write in a burst. Re-arm before reading. No tail -f subprocesses, file
contents, threads or polling loop are involved here.
"""

import logging
import os
import select
import selectors
import stat
from pathlib import Path

LOG = logging.getLogger("magai")


class Changes:
    def __init__(self, bus):
        self.bus = bus
        self.kq = None
        self.by_fd = {}
        self.by_path = {}
        self.events = 0
        self.blocked = set()
        if not hasattr(select, "kqueue") or not hasattr(os, "O_EVTONLY"):
            return
        try:
            self.kq = select.kqueue()
            bus.register(self.kq, selectors.EVENT_READ, "vnode")
        except (OSError, ValueError):
            self.close()
            LOG.warning("direct file notices unavailable, using FSEvents and reconciliation")

    def arm(self, fd):
        flags = select.KQ_EV_ADD | select.KQ_EV_ONESHOT
        notes = (
            select.KQ_NOTE_WRITE
            | select.KQ_NOTE_EXTEND
            | select.KQ_NOTE_DELETE
            | select.KQ_NOTE_RENAME
            | select.KQ_NOTE_REVOKE
        )
        self.kq.control(
            [select.kevent(fd, filter=select.KQ_FILTER_VNODE, flags=flags, fflags=notes)], 0, 0
        )

    def attach(self, p, kind):
        if p in self.by_path:
            return
        fd = None
        try:
            fd = os.open(p, os.O_EVTONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                os.close(fd)
                return
            self.arm(fd)
            self.by_fd[fd] = (p, kind)
            self.by_path[p] = fd
            self.blocked.discard(kind)
        except FileNotFoundError:
            pass
        except OSError as e:
            if fd is not None:
                os.close(fd)
            if kind not in self.blocked:
                LOG.warning("direct notice unavailable source=%s errno=%s", kind, e.errno)
                self.blocked.add(kind)

    def drop(self, fd):
        p, _ = self.by_fd.pop(fd)
        del self.by_path[p]
        os.close(fd)

    def update(self, settings, sources):
        if self.kq is None:
            return
        files = {settings: "config"}
        if sources.enabled and sources.routes.snapshot.get("pid"):
            if sources.enabled & {"chatgpt", "work"}:
                items = [(sources.globaldb.path, "global")]
            else:
                items = []
            if sources.enabled & {"codex", "work"}:
                items.extend(
                    [(sources.hist.history.path, "local"), (sources.hist.state.path, "local")]
                )
            items.append((sources.catdb.path, "catalog"))
            for db, kind in items:
                files[db] = kind
                files[Path(str(db) + "-wal")] = kind
            for path, main in list(sources.tail.paths.values())[-48:]:
                files[path] = "append"
        for p, fd in list(self.by_path.items()):
            if p not in files:
                self.drop(fd)
        for p, kind in files.items():
            self.attach(p, kind)

    def received(self):
        triggered = set()
        try:
            for e in self.kq.control(None, 128, 0):
                fd = e.ident
                if fd not in self.by_fd:
                    continue
                _, kind = self.by_fd[fd]
                self.events += 1
                triggered.add(kind)
                # One-shot events are removed by the kernel. Closing the event
                # fd lets the next batch attach to the replacement inode.
                if e.fflags & (
                    select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME | select.KQ_NOTE_REVOKE
                ):
                    triggered.add("all")
                self.drop(fd)
        except OSError:
            LOG.warning("falling back to directory events")
            self.close()
            triggered.add("all")
        return triggered

    def close(self):
        for fd in list(self.by_fd):
            self.drop(fd)
        if self.kq is not None:
            try:
                self.bus.unregister(self.kq)
            except (KeyError, ValueError):
                pass
            self.kq.close()
            self.kq = None
