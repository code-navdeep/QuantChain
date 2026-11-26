"""
store — every database connection, path and query helper in the system.

Named `store`, NOT `data`. `./data` is the bind-mounted directory holding the
actual SQLite files, mounted at `/app/data` in every container; a directory
sharing that name would collide with it both on the path and in the reader's head.

Holds: connection construction, the database paths, the shared options reader,
and the thesis and alert stores.

⚠ TWO FACTS THAT SHAPE EVERY READER IN THE SYSTEM

`connect_ro` RAISES on a missing file, deliberately — a plain `sqlite3.connect`
silently CREATES an empty database, so a reader pointed at a wrong path would
quietly succeed and return nothing for ever. The consequence is that every read
site carries its own `os.path.exists` guard returning whatever empty result it
already returns.

`with sqlite3.connect(...)` does NOT close the connection — sqlite3's context
manager commits or rolls back a TRANSACTION and leaves the handle open. Use the
`read_only` / `read_write` context managers, which close in a `finally`.

⚠ A plain directory, not a distributed package — see `market/__init__.py`.
"""
