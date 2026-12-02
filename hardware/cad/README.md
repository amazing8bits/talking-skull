# 3D-printed parts

All four parts were designed in Fusion 360 and printed in **PLA** on an **Elegoo Neptune 4 Max**.

![The four printed parts](../../docs/images/printed-parts.png)

| Part | Size (mm) | Hardware | Notes |
|---|---|---|---|
| **Neck bracket, front** | 22 × 72 × 35 | 2 × M4 heat-set inserts (Ø5.7 mm holes) | The half with the inserts |
| **Neck bracket, back** | 37 × 72 × 35 | 2 × M4 screws (Ø4.2 mm clearance holes) | Screws pass through this half, through beam holes 1 and 5, into the inserts in the front half |
| **Jaw servo bracket** | 62 × 32 × 16 | 2 × M2 heat-set inserts (Ø3.2 mm holes), 2 × M2 screws | One piece. Hot-glued inside the skull and held by two M2.6 × 10 mm self-tapping screws from the roof of the mouth |
| **Speaker bracket** | 68 × 58 × 33 | 4 × M4 heat-set inserts (Ø5.8 mm holes), 4 × M4 screws | Ø50 mm opening for the 2" driver. Put car-speaker sealing tape between the speaker and the bracket |

The two neck bracket halves clamp the goBILDA square beam between them and press-fit around the plastic bosses inside the skull, held by friction. See the [build guide](../../docs/build.md#5-neck-pan-drivetrain).

## File types

| Folder | Format | Use it to |
|---|---|---|
| [`stl/`](stl/) | STL | Print the parts in any slicer |
| [`step/`](step/) | STEP | Open and modify the parts in any CAD program (FreeCAD, Onshape, Fusion, SolidWorks…) |
| [`3mf/`](3mf/) | 3MF slicer project | Print exactly as I did: each part already oriented on the bed with the settings below (made in Elegoo Slicer; also opens in OrcaSlicer and Bambu Studio) |
| [`f3d/`](f3d/) | Fusion 360 archive | Open the full Fusion design with its sketches and history, to resize a part for a different skeleton |

## Print settings

All four parts used the same settings (Elegoo Slicer's *0.20mm Standard* profile for the Neptune 4 Max):

| Setting | Value |
|---|---|
| Nozzle | 0.4 mm |
| Layer height | 0.2 mm |
| Walls | 2 |
| Top / bottom layers | 5 / 4 |
| Infill | 15 %, cubic |
| Supports | On: tree supports, auto |
| Brim | Outer only |
| Filament | Elegoo PLA, 220 °C nozzle, 60 °C bed |

Each part was printed in the same orientation it has in the STL and STEP files.

## How the brackets were designed and mounted

The brackets were modeled from measurements taken inside the skull with a **digital caliper**, then printed, test-fitted and adjusted. Each bracket took **about a dozen design revisions** to get right.

The inside of the skull is curved, and the brackets are flat-sided, so they don't follow the curves and there are gaps in places. Each one is held a different way:

- **Jaw servo bracket:** two M2.6 × 10 mm self-tapping screws driven up from the roof of the mouth, plus hot glue to fill the gaps.
- **Speaker bracket:** a very snug fit in the opening, with a little hot glue to keep it in place.
- **Neck bracket:** the two halves screw to each other around the square beam. The assembly is held in the skull **only by friction against the plastic bosses**. It isn't glued, because it needs a little wiggle room while you assemble the head.

## Fitting a different skeleton

These parts were fitted to one specific skeleton. The neck bracket in particular is shaped around the bosses inside this skull, so expect to adjust it for yours. The `.f3d` files are the easiest starting point.

Heat-set inserts go in with a soldering iron. Push them in straight and stop when they're flush with the surface.
