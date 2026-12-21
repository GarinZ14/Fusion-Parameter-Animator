# Fusion Parameter Animator

An Autodesk Fusion add-in for animating your design's **User Parameters**. Star the parameters you want to animate, set keyframes for each one, then preview the motion in the viewport or render it frame by frame to PNG, MP4 and GIF.

## Features

- **Panel.** A palette docked on the right lists every User Parameter. Starring one adds it to Fusion's Favorites, the same star as in *Change Parameters*.
- **Keyframes.** Each favorite parameter gets its own track. A keyframe has a time in seconds, a value (any Fusion expression, e.g. `30 deg` or `2 * width`) and an easing: linear, smoothstep, smootherstep, ease-in-out cubic or hold.
- **Preview.** Scrub through the animation with a slider, or play it in the viewport.
- **Render.** Saves PNG frames plus a CSV of the parameter values for each frame. If ffmpeg is installed it also builds an MP4 and a GIF. For the GIF you can set the frame rate, width and number of colors.
- **Look.** Choose a solid background color and override the model's appearance while rendering (matte, glossy or metal). You can also burn `name = value` labels into the video.
- **Camera.** Keep the current view, fit the model once at the start, or orbit around an axis.
- **Safety.** Parameters are restored to their original expressions when the animation finishes.
- **Saved setups.** Each document's setup is stored in `%APPDATA%\ParamAnimatorPanel\setups.json`.

## Install

1. Download `ParamAnimatorPanel.zip` from [Releases](../../releases), or clone this repo.
2. Copy the `ParamAnimatorPanel` folder to Fusion's add-ins folder:
   - Windows: `%APPDATA%\Autodesk\Autodesk Fusion 360\API\AddIns\`
   - macOS: `~/Library/Application Support/Autodesk/Autodesk Fusion 360/API/AddIns/`
3. In Fusion, open **UTILITIES > ADD-INS** and run **ParamAnimatorPanel**. Tick *Run on Startup* if you want it loaded every time.
4. Optional: install [ffmpeg](https://ffmpeg.org/) to get MP4 and GIF output. The add-in looks for it on `PATH` and in WinGet's package folder, or you can set a path in the panel. Without ffmpeg you only get PNG frames, plus a `make_video.bat` you can run later.

## Usage

1. Open a design in the DESIGN workspace and open the **Parameter Animator** panel.
2. Star the parameters you want to animate.
3. Add keyframes to each track. Running parameters one after another usually reads best.
4. Set the duration, fps, resolution, camera, background and output folder.
5. Use **Preview** to check the motion, then **Render**.

## Tips

- **Test the whole range first.** Some designs break part-way through a parameter range: a fillet or split loses its edge references when the topology changes. Fusion often can't repair this even after the value is set back. Save before rendering. If the timeline shows errors afterwards, close without saving and reopen.
- **Validity can depend on the path.** A value that works when typed in directly can still fail when the animation steps into it frame by frame. Check with **Preview** before a long render.
- **Keep GIFs small.** For flat, mostly grey renders, 64 colors looks almost the same as 256. Width matters far more for file size than the number of colors.

## License

[MIT](LICENSE)
