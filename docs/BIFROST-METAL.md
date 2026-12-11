# Bifrost rendering on Apple Silicon

Apple Silicon backend can submit eligible RGBA8 draws to a Metal render
pipeline. A Metal vertex stage reconstructs clip coordinates from the screen
positions and reciprocal W produced by the guest's vertex job. Metal
rasterizes triangles and perspective-interpolates UVs. Guest vertex jobs
themselves still execute on the CPU and write their varying buffers through
existing store journal.

Direct texture exports and solid fills share cached Metal shaders. Backend
also lowers a subset of single-texture, FP16-preloaded fragment programs to
straight-line Metal Shading Language. This subset includes packed FP16 ADD and
FMA with finite exports and bounded sensitivity to sample precision. Device caches up to 32 lowered programs using the decoded clauses and relevant
preload state. Uniform values are supplied per draw and excluded from the
cache key. Each program's Metal library is compiled once, with a cached render
pipeline for each eligible blend configuration.

Metal samples the validated, single-level textures using nearest or bilinear
filtering and repeat or clamp-to-edge addressing. Unnormalized coordinates use
the texture dimensions to convert to normalized coordinates. For eligible
nearest-filtered draws, the CPU resolves separable affine texel coordinates
before Metal samples at texel centers. This preserves the reference's choice
at texel boundaries. Metal implements opaque replacement, premultiplied
source-over and the supported source-alpha equation. Draws outside this
subset, including sparse tile maps and other blend equations, use the
existing compute or CPU renderer.

CPU still checks shader routing, renderer state, descriptors, texture
mappings, and output writeback. It also derives the exact row spans from the
reference's 8-bit subpixel edge equations, top-left bias, and framebuffer
bounds. Fragment stage discards samples outside those spans. Metal's
visibility count has to match the CPU's total before the renderer copies back
any pixels. A coverage mismatch or Metal error leaves the original image
available for fallback. The same CPU path performs guest writeback and
reports job status and MMU faults.

## Pixel comparisons

Reference is the CPU renderer. Pixel error is the maximum absolute
difference in any 8-bit RGBA channel, measured over every target pixel.
Coverage, job status, fault metadata, counters, and bytes outside the target
are checked exactly in the regression fixtures.

| Native fixture | Maximum allowed RGBA8 error |
| --- | ---: |
| Opaque solid or direct nearest texture export | 0 |
| Direct nearest with premultiplied blending | 1 |
| Direct bilinear, including perspective with repeat and pixel-coordinate clamp | 2 |
| Bilinear with the supported packed FP16 arithmetic and blend | 3 |

Metal filtering and blend rounding can affect the last displayed bits. The
table describes the validated single-draw comparisons. Error can accumulate
when several approximate draws blend into the same target. The bilinear path
limits texture dimensions, coordinates and reciprocal W to its tested
precision range. Fragment programs outside the checked FP16 range use the
existing renderer.

Run the reference and Metal comparisons with
`python3 tests/test_raster_executor.py`. The warmed benchmark compares every
target byte while timing the fragment job, including texture reads and guest
writeback. It excludes tiler execution, Android, and scanout.

```sh
python3 tests/test_raster_executor.py --benchmark
```

On an Apple M3 Max, seven warmed 1280×720 jobs per backend gave these medians.
Both fixtures used bilinear sampling, packed FP16 arithmetic, and blending.
Perspective mesh used 32 triangles and varied reciprocal W. Compute
column used the preceding Metal backend with the same fixtures.

| Fixture | CPU | Previous Metal compute | Metal render | Speedup over CPU | Observed maximum RGBA8 error |
| --- | ---: | ---: | ---: | ---: | ---: |
| UI composite | 135.70 ms | 2.43 ms | 2.79 ms | 49× | 2 |
| Perspective mesh | 237.79 ms | 6.57 ms | 3.18 ms | 75× | 2 |

QEMU log reports `render-pixels` separately from all Metal pixels.
`GEN5W_GPU_METAL=0` selects CPU renderer on macOS. Linux builds use CPU
renderer.
