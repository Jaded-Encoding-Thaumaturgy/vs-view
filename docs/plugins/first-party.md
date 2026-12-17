---
icon: lucide/package-check
title: First-Party Plugins
---

# First-Party Plugins

First-party plugins are official components integrated directly into the **VSView** source code and distributed with each release.

<div class="grid cards" markdown>

- :lucide-audio-lines: **Audio Convert**

    ---

    An [AudioNode](https://www.vapoursynth.com/doc/pythonreference.html#vapoursynth.AudioNode) processor for converting audio sample types and resampling audio clips for playback.

    [:lucide-move-right: Details](#audio-convert)

- :lucide-pipette: **Color Picker**

    ---

    Inspect precise pixel values directly from the viewport. View both rendered RGB and raw source values in real-time.

    [:lucide-move-right: Explore Color Picker](#color-picker)

- :lucide-list-video: **Frame Properties**

    ---

    Inspect and filter frame properties attached by VapourSynth filters.

    [:lucide-move-right: Explore Frame Properties](#frame-properties)

- :lucide-clapperboard: **Scening**

    ---

    Create, manage, and export scene ranges or video clips. Supports custom parsers and serializers.

    [:lucide-move-right: Explore Scening](#scening)

- :lucide-scan: **Region Selector**

    ---

    Select and adjust precise regions in the viewport for cropping and inspection.

    [:lucide-move-right: Explore Region Selector](#region-selector)

- :lucide-film: **Frame Strip**

    ---

    Display previous and next frames around the current frame.

    [:lucide-move-right: Explore Frame Strip](#frame-strip)

- :lucide-copy: **Overlay**

    ---

    Overlay one or more other video outputs on top of the current frame for wipe, region, or blend comparisons.

    [:lucide-move-right: Explore Overlay](#overlay)


</div>

---

## Audio Convert

The Audio Convert plugin integrates a specialized [AudioNode](https://www.vapoursynth.com/doc/pythonreference.html#vapoursynth.AudioNode) processor into the **VSView** pipeline for reconciling differences between script audio and system playback capabilities.

Configure a target bidepth, sample type, sample rate and dither type in the **Settings** menu under the section **Plugin - Audio Convert**

---

## Color Picker

The Color Picker dock tool allows you to inspect precise pixel values at any position in the frame.

<figure markdown="span">
    ![Color Picker dock showing source and rendered pixel values](../assets/colorpicker_dock.png){ loading=lazy }
</figure>

### How to Use

1.  Click the **Pipette icon** in the toolbar to activate the tool.
2.  **Hover the mouse** over the viewport to see real-time pixel data.
3.  **Right-click** or click the tool icon again to deactivate.

### Data Provided
The inspector provides two sets of values for the selected pixel:

- **Rendered Values:** The RGB values as they appear after the internal **VSView** rendering pipeline.
- **Source Values:** The raw, underlying sample values directly from the VapourSynth clip.

---

## Frame Properties

The Frame Properties panel displays metadata attached to each frame by VapourSynth filters.

<figure markdown="span">
    ![Frame Properties panel showing metadata for the current frame](../assets/frameprops_panel.png){ loading=lazy }
</figure>

### Features
- **Categorization:** Properties are grouped into logical categories (e.g., Video, Metrics, Field).
- **Filtering:** Search box in the toolbar to filter properties in real-time by key or value across both categorized and raw views.
- **Formatters:** Values are automatically formatted into readable strings based on their type.
- **Context Menu:** Right-click a property to display a context menu with options to copy the property value or its key.

!!! abstract "Extended Functionality"
    For additional property categories and formatters, see [FrameProps Extended](second-party.md#frameprops-extended).

!!! warning "Performance & Display Limits"
    - Excessively large property values (such as long strings, byte buffers, or large lists) are automatically truncated for display.
    - If a frame contains more than 100 properties, loading is skipped entirely to maintain interface responsiveness.

---

## Scening

The Scening dock tool is designed for creating, managing, and exporting scene ranges.

<figure markdown="span">
    ![Scening dock showing scene ranges](../assets/scening_dock.png){ loading=lazy }
</figure>

### Scene Management

The upper panel manages **scenes**, which are named containers for ranges. Each scene has a customizable color, can be bound to specific outputs, and has a display toggle to control timeline visibility.

- **:lucide-plus: Create new scene** adds a new scene.
- **:lucide-x: Delete** removes a scene. If the scene has ranges, Scening asks first.
- The **Color** swatch changes the scene's color.
- The **Outputs** column restricts a scene to specific video outputs.
- The **Display** checkbox toggles the scene's visibility on the timeline.
- **Duplicate scene**, in the right-click menu, makes a copy of a scene.

### Scenes from a script

A script can also declare scenes itself with [`set_scening`][vsview.api.set_scening]:

```python
from vsview import set_scening

set_scening("OP", [(0, 2157, "opening"), 2158])
set_scening("ED", [("0:21:30.000", "0:23:00.000")], color="#e67e22", outputs=0)
```

These scenes sit at the top of the list with a :lucide-lock: lock.

Since the script owns them, they are read-only and are not saved with your own scenes: they simply come back each time the script runs.
Their **Display** and **Outputs** settings stay adjustable, and they survive reloads for as long as the workspace is open.

Clicking the lock gives you an editable copy of the scene.

### Adding Ranges

The lower panel shows the ranges belonging to the selected scene. You can either build ranges using the **Mark in / Mark out** workflow, or add the current frame directly as a single-frame range.

Use the standard range workflow when you want a span:

1. Navigate to the desired start frame on the timeline.
2. Press ++q++ (or click **Mark in**) to set the start point.
3. Navigate to the desired end frame.
4. Press ++w++ (or click **Mark out**) to set the end point.
5. Press ++e++ (or click **Add range**) to commit the range to the selected scene.

Use the single-frame workflow when the range should start and end on the same frame:

1. Navigate to the desired frame on the timeline.
2. Press ++r++ (or click **Add frame**) to add that frame as a range to the selected scene.

Each range displays its **Start Frame**, **End Frame**, **Start Time**, **End Time**, and an optional **Label**.

The **End Frame** is the final frame in a range, and its **End Time** is when that frame starts.

If you prefer Python-style ranges, go to **Settings** -> **Plugin - Scening** and turn on **Enable exclusive (Python-style) ranges**. This displays and handles end frames as `last frame + 1` (like a Python slice) without changing your stored data.

### Keyboard Shortcuts

| Shortcut | Action                           |
| :------- | :------------------------------- |
| ++q++    | Toggle range start (Mark in)     |
| ++w++    | Toggle range end (Mark out)      |
| ++e++    | Validate / add the pending range |
| ++r++    | Add the current frame as a range |
| ++del++  | Remove selected range or scene   |

Each shortcut is customizable in the **Settings** menu.

To jump between the ranges shown on the timeline, use the [notch seeking](../usage/workspaces/workspace.md#4-timeline) shortcuts of the workspace.

### Timeline Integration

When a scene's **Display** checkbox is enabled, its ranges are drawn as colored notches directly on the timeline.
Hovering over a notch displays a tooltip with the range label (if set).
Scenes can be filtered per output, so only relevant ranges are shown for the active video tab.

### Import & Export

The toolbar provides **Import scene...** and **Export scene...** buttons for working with external files.

#### Supported Import Formats

| Format                   | Extension      |
| :----------------------- | :------------- |
| Aegisub Advanced SSA     | `.ass`         |
| OGM Chapters             | `.txt`         |
| Matroska XML Chapters    | `.xml`         |
| XviD Log                 | `.txt`, `.log` |
| QP File                  | `.qp`, `.txt`  |
| Wobbly File              | `.wob`         |
| Python List (Frames)     | `.txt`         |
| Python List (Timestamps) | `.txt`         |

#### Supported Export Formats

| Format                   | Extension |
| :----------------------- | :-------- |
| OGM Chapters             | `.txt`    |
| QP File                  | `.qp`     |
| Python List (Frames)     | `.txt`    |
| Python List (Timestamps) | `.txt`    |

#### Video Clip Export

You can export selected ranges directly to video files:

1. Select one or more ranges in the lower panel.
2. **Right-click** and choose **Export** -> **H.264 (8-bit YUV)** (`.mp4`) or **Lossless FFV1** (`.mkv`).
3. Choose a destination file (single range) or base name (batch export).

Exports run asynchronously in the background via FFmpeg (path configurable in **Settings** -> **Plugin - Scening**).
The workspace is blocked while an export runs, so you cannot reload or play the script until it finishes.

!!! Abstract "Extended Functionality"
    Developers can register custom parsers and serializers via the plugin hook system.
    See the [Scening Tool API](../api/developer/tools/scening.md) for details.

---

## Region Selector

The Region Selector tool defines rectangular regions within the frame, primarily for generating VapourSynth crop parameters.

<figure markdown="span">
    ![Region Selector dock](../assets/region_selector_dock.png){ loading=lazy }
</figure>

### Features

- **Boundary Adjustment:** Direct control over Left, Right, Top, Bottom, Width, and Height via spin boxes.
- **Snap to Modulo:** Selection boundaries snap to the `mod` value defined in settings (e.g., mod 2, mod 4).
- **Code Generation:** Generates VapourSynth snippets (e.g., `std.Crop`) based on the active selection.
- **Interactive Overlay:** Resizable and movable region overlay with corner/edge handles.

### How to Use

1.  Click the **Frame Corners** icon or press ++c++.
2.  **Left-click and drag** in the viewport to define the initial region.
3.  Adjust boundaries using the **handles** or **spin boxes**.
4.  Click the **Clipboard icon** to copy the generated code.
5.  Click the **X-Circle icon** or press ++c++ to deactivate.

### Keyboard Shortcuts

| Shortcut | Action                      |
| :------- | :-------------------------- |
| ++c++    | Toggle Region Selector tool |
| ++esc++  | Clear current selection     |

Shortcuts, mod and code snippets are configurable in the **Settings** menu.

---

## Frame Strip

The Frame Strip dock displays previous and next frames around the current frame of the active video output.

### Features

- **Adaptive Layout:** Switches between horizontal and vertical orientation based on dock dimensions.
- **Click-to-Seek:** Left-click a neighbor frame to seek the viewport to that frame.
- **Frame Labels:** Displays the slot offset and frame number (e.g., `-1 (1041)`, `+1 (1043)`).
- **Context Menu:** Right-click a slot to save or copy its frame, or to configure **Neighbors** (`1`–`5`), **Step**, and **Show current frame**.

Default values can also be configured in **Settings** -> **Plugin - Frame Strip**.

=== "Vertical view"

    <figure markdown="span">
        ![](../assets/frame_strip_vertical.png)
    </figure>

=== "Horizontal view"

    <figure markdown="span">
        ![](../assets/frame_strip_horizontal.png)
    </figure>

---

## Overlay

The Overlay dock draws one or more video outputs on top of the current frame in the main view,
for wipe, region, or blend comparisons.

### Features

- **Layers:** Each layer draws its own source output, clipped to its own rectangle, with its own opacity, blend mode, outline color, and outline width.
  Add a layer with the **Plus** button, and remove one with the **X-Circle** button on its row. A new layer starts with no region.
- **Live Updates:** Overlays re-render on every frame change, including during playback.
- **Persistence:** The enabled state and the layers (source, opacity, rectangle, color, width, blend mode, and whether the region was drawn) are saved per workspace and re-applied after a reload.

!!! note "SDR only"

    Overlays are only shown for SDR outputs. When the active output is HDR, the tool is disabled and its overlays are hidden.

### How to Use

1.  Click the **Copy** icon to turn overlays on. If there are no layers yet, one is created with the current output and no region yet.
2.  Pick another output in the layer's **source dropdown**.
3.  With the layer's radio button selected and editing on (**Frame Corners**), drag in the viewport to draw the layer's region, then drag its handles to adjust the compared region.
4.  Use the layer's **opacity slider** to blend and its **blend mode dropdown** to change how it composites. The **color** swatch and **px** box change the rectangle outline.

In **Settings** -> **Plugin - Overlay** you can choose whether overlays are shown when a workspace loads. The layers themselves are configured in the dock and saved automatically.
