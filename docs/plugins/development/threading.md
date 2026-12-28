---
icon: lucide/cpu
title: Threading & Lifecycle
---

# Threading & Lifecycle

VSView runs Qt widgets on the main GUI thread while VapourSynth frame evaluation, script loading, and playback run on background threads.
Following VSView's **Main → Background → Main** pattern keeps the UI responsive and prevents crashes during seeks, reloads, and workspace teardown.

## The Main → Background → Main Model

```mermaid
flowchart LR
    M1["Main Thread<br/>Snapshot Qt/API state & generation"] --> BG["Background Thread<br/>env_scope / ui_scope<br/>vs_context() & frame work"]
    BG --> M2["Main Thread<br/>QtFuture .map / .then<br/>on_loop=True, owner=self, when=..."]
```

1. **Main thread (prepare)**: Read any Qt widget values, `self.api.current_voutput`, `self.api.current_frame`, settings,
   and a generation token (`self.api.generation` or a local counter).
   Never touch Qt widgets from a worker thread.
2. **Background thread (compute)**: Run VapourSynth frame requests, filtering,
   or I/O through a workspace [`TaskScope`](../../api/developer/index.md#vsview.api.TaskScope).
3. **Main thread (apply)**: Attach a [`QtFuture`](../../api/developer/index.md#vsview.api.QtFuture) continuation with `on_loop=True`, `owner=self`,
   and a `when=` staleness guard so results are only applied if the widget is still alive and the request is still current.

## Hook Execution Threads

Some [`WidgetPluginBase`](../../api/developer/index.md#vsview.api.WidgetPluginBase)
and [`PluginGraphicsView`](../../api/developer/index.md#vsview.api.PluginGraphicsView) hooks
are guaranteed to run on the **Main** thread, while others run on a **Background** thread or an **Unspecified** thread.

Check each hook's **Execution Thread** note in the [Developer API Reference](../../api/developer/index.md#vsview.api.WidgetPluginBase)
before touching Qt widgets inside it. When a hook may run off the main thread, marshal UI work back
with [`from_thread`](../../api/developer/index.md#vsview.api.from_thread)
or [`@run_in_loop`](../../api/developer/index.md#vsview.api.run_in_loop).

!!! warning "Avoid blocking `return_future=False` unless required"
    `@run_in_loop(return_future=False)` blocks the calling thread until the main loop runs the function.

    Prefer async fire-and-forget (`@run_in_loop` or `from_thread(...)`) to avoid deadlocks with workspace teardown or frame callbacks.

## Choosing a `TaskScope`

[`PluginAPI`](../../api/developer/index.md#vsview.api.PluginAPI) exposes two workspace-managed [`TaskScope`](../../api/developer/index.md#vsview.api.TaskScope) instances.
Always schedule plugin background work on one of them rather than spawning raw [`threading.Thread`][threading.Thread]s or unscoped `to_thread` calls:

- **[`self.api.env_scope`](../../api/developer/index.md#vsview.api.PluginAPI.env_scope)**:
  Use for any task that touches VapourSynth clips, frames, or [`self.api.vs_context()`](../../api/developer/index.md#vsview.api.PluginAPI.vs_context).
  The workspace waits for `env_scope` tasks to drain before disposing its VapourSynth environment on reload or close.
- **[`self.api.ui_scope`](../../api/developer/index.md#vsview.api.PluginAPI.ui_scope)**: Use for workspace-bound work that does **not** touch VapourSynth
  (writing exported files, decoding images, network requests).
  It is tracked for workspace shutdown without blocking VapourSynth environment reloads.

Both scopes provide the same methods. Each accepts a regular function or a coroutine function and returns a [`QtFuture`](../../api/developer/index.md#vsview.api.QtFuture):

- [`to_thread`](../../api/developer/index.md#vsview.api.TaskScope.to_thread): Runs `func` on the default thread pool.
- [`to_thread_named`](../../api/developer/index.md#vsview.api.TaskScope.to_thread_named): Same as `to_thread`, but labels the task with `name`.
  The name shows up in the thread name, in logs, and in [`pending_tasks()`](../../api/developer/index.md#vsview.api.TaskScope.pending_tasks) / [`wait()`](../../api/developer/index.md#vsview.api.TaskScope.wait) filters.
  Prefer it over `to_thread` in plugin code.
- [`to_thread_in_lane`](../../api/developer/index.md#vsview.api.TaskScope.to_thread_in_lane):
  Same as `to_thread_named`, but runs on a specific [`TaskLane`](../../api/developer/index.md#vsview.api.TaskLane) thread pool.
  Lanes are separate pools, so a task that blocks while waiting on other tasks cannot starve the work it is waiting for.

!!! tip
    Most plugins only need `to_thread_named` on the default lane.
    Reach for `to_thread_in_lane` when a task blocks on other scope tasks.

```python
fut = self.api.env_scope.to_thread_named("AnalyzeFrame", self._analyze_frame, clip, frame_n)
waiter = self.api.env_scope.to_thread_in_lane(TaskLane.WAITER, "WaitForExport", self._wait_for_export, futures)
```

If you prefer a decorator, pass the scope as `owner` to [`@run_in_background`](../../api/developer/index.md#vsview.api.run_in_background):

```python
@run_in_background(name="AnalyzeFrame", owner=self.api.env_scope)
def work() -> float:
    with clip.get_frame(frame_n) as frame:
        return float(frame.props.get("PlaneStatsAverage", 0.0))
```

## Guarding UI Callbacks with QtFuture

Every `TaskScope.to_thread*`, `@run_in_background`, and `from_thread` call returns a [`QtFuture`](../../api/developer/index.md#vsview.api.QtFuture). Its `.map()`, `.then()`, `.catch()`, and `.add_loop_callback()` methods accept three key options:

- **`on_loop=True`**: Runs the callback on the Qt main thread.
- **`owner=self`** *(requires `on_loop=True`)*: Checks `Shiboken.isValid(owner)` on the main thread right before running the callback.
  If the widget (or any `QObject` in a sequence of owners) was destroyed while the background task was in flight,
  the callback is skipped cleanly instead of raising a C++ deleted-object error.
- **`when=lambda: ...`**: Predicate evaluated on the callback thread. Use it with [`self.api.generation`](../../api/developer/index.md#vsview.api.PluginAPI.generation) (which increments on reload and close) and/or a plugin-local request counter to drop stale results.
- **`ignore_cancelled=True`** *(on `.then()` / `.catch()`)*: Prevents normal cancellations (such as a skipped `owner`/`when` guard or [`BlockerRefusedError`](../../api/developer/index.md#vsview.api.BlockerRefusedError)) from being reported as errors.

```python
gen = self.api.generation

self.api.env_scope.to_thread_named("ComputeStats", compute, clip, frame_n).then(
    self._apply_stats,
    self._show_error,
    on_loop=True,
    owner=self,
    when=lambda: gen == self.api.generation,
    ignore_cancelled=True,
)
```

## Thread Assertions

Use [`assert_main_thread`](../../api/developer/index.md#vsview.api.assert_main_thread) and [`assert_not_main_thread`](../../api/developer/index.md#vsview.api.assert_not_main_thread) at the entry points of helper methods to catch threading mistakes early during development:

```python
def _extract_data(self, clip: vs.VideoNode, n: int) -> dict[str, Any]:
    assert_not_main_thread("MyPlugin._extract_data")
    ...
```

## VapourSynth Environment & Frame Lifetimes

### Activating the Environment (`vs_context`)

Standard callbacks such as `PluginGraphicsView.get_node` and `NodeProcessor.prepare` already run inside the workspace's VapourSynth environment.
Anywhere else, wrap VapourSynth filter graph construction in [`self.api.vs_context()`](../../api/developer/index.md#vsview.api.PluginAPI.vs_context):

```python
with self.api.vs_context():
    stats_clip = clip.std.PlaneStats()
```

!!! note "When lifecycle exceptions occur"
    [`NoEnvironmentError`](../../api/developer/index.md#vsview.api.NoEnvironmentError),
    [`NoCurrentVideoOutputError`](../../api/developer/index.md#vsview.api.NoCurrentVideoOutputError), and
    [`NoCurrentViewError`](../../api/developer/index.md#vsview.api.NoCurrentViewError) only raise at
    lifecycle boundaries:

    - Before the first load completes
    - After a failed load
    - Between environments during a reload
    - While the workspace is closing (for example, inside a `register_on_destroy` callback, `on_hide`,
      `on_global_settings_changed`, `on_local_settings_changed`, a `QTimer`, or a `globalSettingsChanged` slot).

    You do **not** need to wrap every `api.current_voutput`, `api.current_view`,
    or `api.vs_context()` call in `try`/`except` inside normal loaded-lifecycle hooks.

### Closing VideoFrame Deterministically

Always close [VideoFrame][vapoursynth.VideoFrame] instances promptly so VapourSynth can reclaim frame buffers and tear down environments cleanly:

- Use a context manager when consuming a frame in the same function: `with clip.get_frame(n) as frame:`.
- If a background task returns a [VideoFrame][vapoursynth.VideoFrame] to a main-thread callback, wrap consumption in `try ... finally: frame.close()`
  (and close it if the callback is skipped).
- Frames passed into [`WidgetPluginBase.on_playback_frame`](../../api/developer/index.md#vsview.api.WidgetPluginBase.on_playback_frame)
  and [`PluginGraphicsView.on_current_frame_changed`](../../api/developer/index.md#vsview.api.PluginGraphicsView.on_current_frame_changed)
  are closed automatically right after the hook returns. Never store references to them past the return of the hook.

## Workspace Teardown & Blocking

### Cleaning Up on Reload or Destroy

Register a cleanup callback with [`self.api.register_on_destroy`](../../api/developer/index.md#vsview.api.PluginAPI.register_on_destroy)
whenever your plugin caches [VideoNode][vapoursynth.VideoNode]s, per-output state, or timers:

```python
self.api.register_on_destroy(self._on_env_release)
```

- Runs on the GUI thread inside the environment before every reload, after a failed load, and when the workspace closes.
- Clear cached [VideoNode][vapoursynth.VideoNode] references here to avoid invalid Python wrappers after environment teardown.
- If the callback returns a `Future` (or an iterable of `Future`s), the workspace awaits them off the GUI thread before disposing the environment.
- Bound [QObject][PySide6.QtCore.QObject] methods auto-unregister when the object is destroyed.

### Blocking Reloads and Seeks

For long-running operations that must not be interrupted by a reload, seek, or playback start,
acquire [`self.api.blocker(self)`](../../api/developer/index.md#vsview.api.PluginAPI.blocker):

```python
with self.api.blocker(self):
    for frame in clip.frames[start:end](close=True):
        ...
```

Passing `self` binds the hold to your widget's lifetime so it is automatically released if the widget is destroyed.
If the workspace is already reloading or closing,
entering the context raises [`BlockerRefusedError`](../../api/developer/index.md#vsview.api.BlockerRefusedError) (a `Cancelled` subclass),
which ends background tasks quietly.
