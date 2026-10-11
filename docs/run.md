# Generate links

```
python3 -m link_gen.cli generate \
  --carrier carriers/chainlink_v10.step \
  --profile carriers/chainlink_v10.profile.json \
  --family tag36h11 \
  --wrist both
```

Writes:

```
outputs/
  spacer_chainlink_v10.stl            # tagless link, same size as the tag links
  spacer_chainlink_v10_original.stl   # the unmodified (shorter) carrier, snaps in too
  left_wrist/                # ids 0-7:   *_body.stl, *_insert.stl, manifest.csv, metadata.json
  right_wrist/               # ids 20-27: same
```

## Options

| flag | default | meaning |
|---|---|---|
| `--wrist left\|right\|both` | `both` | which set(s) to write; each goes in `<out-dir>/<wrist>_wrist/` |
| `--ids` | left `0-7` | ids for the left (or only) wrist: range `0-7`, list `0,2,5`, or one id |
| `--right-ids` | `20-27` | ids for the right wrist |
| `--tag-size` | `16` | full tag footprint in mm, quiet zone included; must fit in `spine_len + extra_length` and `spine_width` |
| `--trim-quiet-zone` | off | drop the bitmap's built-in white ring, so `--tag-size` is the black border square itself and the light body around the insert serves as the quiet zone. Same link, bigger tag; see below |
| `--extra-length` | `11` | mm added to the spine. Tag links are longer than plain links; alternate with spacers to size the band |
| `--spine-thickness` | carrier's | thin the new spine to this many mm, taken from the face opposite the tag so the tag face stays flush with the joint ends. Offsets the bulk of a longer spine |
| `--pocket-depth` | `0.4` | insert thickness in mm; 0.3–0.5 for a 0.4 mm nozzle |
| `--tag-face z_max\|z_min` | from profile | which spine face gets the tag; see [carriers.md](carriers.md) |
| `--out-dir` | `outputs` | output root |

`python3 -m link_gen.cli families` lists the supported families.

## Bigger tags on the same link

The default cuts the whole 10×10 bitmap, white ring included, so a 16 mm
footprint is only a 12.8 mm tag. The body is the light colour anyway, so
that ring is wasted spine. `--trim-quiet-zone` cuts just the 8×8 black
square and lets it fill the spine:

```
python3 -m link_gen.cli generate ... --trim-quiet-zone --tag-size 16 --out-dir outputs/v2-bigtag16
```

Link dimensions are identical to the default; the tag goes from 12.8 mm to
16 mm (2.0 mm modules) with 1 mm of light spine left on each side in X plus
the coplanar joint-end faces beyond that. `--tag-size 18` fills the spine
edge to edge; past 16 mm the quiet zone is whatever light body the
neighbouring link shows, so test-print one before doing a full set.

For a tag larger than the spine, lengthen the spine and take the extra bulk
back out of its thickness. The carrier's width caps the tag at ~22 mm:

```
python3 -m link_gen.cli generate ... --trim-quiet-zone --tag-size 20 \
  --extra-length 16 --spine-thickness 4 --out-dir outputs/v3-bigtag20
```

That is a 20 mm tag (2.5 mm modules) on a 40.4 mm link, 4 mm thick across
the spine, 14% longer than the default link. `spacer_*.stl` in the same
folder is the tagless version of that same link, so the band is all one
length and thickness; `spacer_*_original.stl` is the shorter unmodified
carrier, which snaps in too.

## Verify

Rasterizes each insert as a camera would see the printed face and runs a real
AprilTag detector on it. Catches mirroring or module-size mistakes before you
print. Results are written into that folder's `metadata.json`.

```
python3 -m link_gen.verify outputs/left_wrist
python3 -m link_gen.verify outputs/right_wrist
```

## Choosing a family, size, and ids

- `tag36h11` is the safe default: best false-positive rejection, which
  matters when footage is processed unsupervised.
- `tag25h9` has a simpler pattern; worth trying if motion blur is the limit
  (fast wrist movement, camera close and moving).
- Keep modules ≥ ~1.2 mm on a 0.4 mm nozzle. A 10×10 family at 16 mm gives
  1.6 mm modules; below ~12 mm total you're fighting print resolution.
- Give every link a unique id and reserve a separate block per wrist
  (left 0-7, right 20-27) so one visible tag tells you which wrist it is.
