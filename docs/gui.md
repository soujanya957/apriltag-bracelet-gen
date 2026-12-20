# GUI: tag any flat face of any STL

Not limited to bracelet links: upload any closed STL, click a flat face, pick a
tag, and export a body + insert pair for the same two-colour print workflow
as the links ([printing.md](printing.md)).

```
./run-gui.sh                 # opens http://localhost:8765
./run-gui.sh --port 9000     # other options: --out-dir DIR, --no-browser
```

The first run creates `.venv` (with uv if installed, otherwise Python
3.10–3.12) and installs `requirements-gui.txt`. Later runs reinstall only if
a requirements file has changed. On Windows, or with your own environment,
run `pip install -r requirements-gui.txt` and then
`python -m link_gen.cli gui`. The page
loads three.js from a CDN and tags are fetched from the AprilTag image repo,
so it needs internet the first time (tags are cached in `.cache/tags/`).

## Steps

1. **Upload** an STL: click the box or drop the file on it. Units are assumed
   mm, and the model must be a closed solid (small holes get patched).
2. **Click a flat face.** Faces darken on hover, and faces under 9 mm² can't
   be picked. The tag starts centred and sized to fit. Click the face again to
   move it.
3. **Tag:** pick the family and ID; the label shows the valid range.
   *Max fit* sets the largest size that fits, keeping *Min border* of light
   body around the tag. The outline on the model turns red when the tag
   doesn't fit. *↻ 90°* (or the R key) rotates it. *Insert depth* is the pocket
   thickness (0.3–0.5 mm for a 0.4 mm nozzle).
   - *Advanced → Size is the black border* is on by default and matches the
     CLI's `--trim-quiet-zone`: the light body around the tag is the quiet zone.
     Untick it to count the bitmap's white ring in the size.
4. **Generate.** The tag face is decoded with pupil-apriltags as a check. Then
   download the .zip or the individual files. *Preview result* shows the
   exported body and insert in the view.

## Output

`outputs/surface/<stl>_<family>_<id>/` (change with `--out-dir`):

```
<stem>_body.stl      light filament
<stem>_insert.stl    black, sits flush in the body's pockets
metadata.json        family, id, decoded ids, pose size, tag pose in the STL's frame
<stem>.zip           all three
```

`metadata.json`'s `pose_size_mm` is the black border's outer edge, which is
the size to pass a pose estimator. `tag_pose_in_stl_frame` gives the tag centre
and its axes (x right and y up as read from outside, normal pointing out of the
face) in the STL's coordinates. Use it to turn a detected tag pose into the
object's pose.

## Notes

- **Orientation.** At 0° on a top face the tag reads upright looking down with
  +Y up. On a bottom face it reads correctly from below. On a side face its
  "up" is world +Z.
- Exported anyway, with a warning, when: the tag runs off the flat face (the
  insert is clipped to the part), the light border is under the minimum, the
  pocket splits the body (a wall thinner than the insert depth), or the
  check doesn't decode the expected id.
- The geometry is in `link_gen/surface_tag.py`. It can be used from Python
  without the GUI: `load_model` → pick a region → `build`.
