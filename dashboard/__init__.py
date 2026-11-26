"""
dashboard — the Plotly Dash web UI, served on 127.0.0.1:8055.

Reads every database and writes none of them.

`app.py` currently holds the whole thing. It is split into theme / format / reads
/ selectors / scores / panel / marquee / drawers / charts / layout / callbacks in
a later phase, and `app.py` is left holding the app factory it is named for.

---------------------------------------------------------------------------
⚠ THE CALLBACK REGISTRY IS NOT WIRED UP FROM HERE. Read this before "fixing" it.
---------------------------------------------------------------------------
The callbacks use dash's app-independent `@callback`, not `@app.callback`,
because `app` is built inside `create_app()`. They register into a module-level
global registry that Dash merges into the app inside `_setup_server()` — at
SERVER START, not at `Dash()` construction — and that merge POPS the registry.

Two consequences:

  * a module defining callbacks that is never imported contributes NOTHING, and
    the page then renders perfectly with every control dead. No exception, no log
    line, nothing on screen.
  * `create_app()` may be called ONCE per process. A second app gets zero
    callbacks, silently.

So every callback module must be imported before the server starts — and it is
tempting to guarantee that HERE, since `__init__.py` runs first no matter which
submodule is imported. DO NOT. That would drag every reader, every builder,
pandas and plotly into any import of any dashboard submodule, including the pure
chart builders that tests exercise without an app.

**`app.py` imports the callback modules explicitly, at its own top, with the
reason stated there.** `test_all_callbacks_reach_the_app` asserts the count and
is the only guard that exists against this failure.

⚠ Docstring-only, like every `__init__.py` in this tree.
"""
