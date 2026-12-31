# Blender → Unreal Bridge

Move your Blender scene or models into Unreal Engine in two clicks: one in Blender to export, one in Unreal to import.

Free and open source (GPL-3.0).

## What you need

- Blender 5.x (tested on 5.3)
- Unreal Engine 5.8 or newer (made for 5.9)

## Install

**Blender:** install `unreal_bridge.zip` like any other extension (Edit > Preferences > Get Extensions > Install from Disk), or run:
```bash
blender --command extension install-file -r user_default -e unreal_bridge.zip
```

**Unreal:** close Unreal, unzip `BlenderBridge_UnrealPlugin.zip`, then run:
```bash
bash install_unreal_plugin.sh "/path/to/YourUnrealProject"
```
This copies the plugin into your project and switches it on.

## How to use it

1. In Blender, press **N** to open the side panel and go to the **Unreal** tab.
2. Pick your settings and press **Export to Unreal**. A progress bar shows how far along it is. Press **Esc** to cancel.
3. In Unreal, open the **Blender Bridge** menu at the top and pick one:
   - **Quick Import**: one click. Everything is rebuilt from Blender.
   - **Advanced Import...**: opens a window that shows what's coming before anything happens.

Both import the most recent export (Advanced Import can also open any other export with **Browse**).

## Advanced Import

**First import:** everything is listed by type (meshes, materials, lights, cameras, camera animation, world / HDRI). Untick what you don't want in Unreal, for example all the lights and the HDRI.

**Re-import:** every item shows what changed:

- **New**: not in Unreal yet
- **Changed in Blender**: Blender has a newer version
- **Changed in Unreal**: you edited it in Unreal
- **Changed in both**: you edited it in Unreal and Blender changed it too
- **Unchanged**: nothing to do
- **Gone from Blender**: still in Unreal but no longer in the export (tick to delete it)

Where Blender and Unreal differ, you choose what wins:

- **Material instances**: *Use Blender*, *Keep Unreal*, or *Merge*. Merge keeps the settings you changed in Unreal and takes everything else from Blender.
- **Scattered foliage**: *Use Blender* or *Keep Unreal* (keeps what you painted or erased).
- **Camera animation**: *Use Blender* or *Keep Unreal*. Either way, tracks you added under a camera in the Level Sequence stay, and so does your camera cut.

Unticked items are left exactly as they are in Unreal. Actors in the map, Blueprints and characters are always rebuilt from Blender. Your choices are remembered for the next Advanced Import of the same export.

The window uses PySide6 (Qt). The first time you open it, it offers to install PySide6 for Unreal's Python (a one-time download of about 250 MB into `~/.local/share/blender_bridge`, shared by all projects).

## Settings

### Mode

- **Assets**: exports only the objects you selected and lays them out in a row in Unreal so you can look at them. Use this when you just want models in your project.
- **Scene**: exports the whole scene and builds a new level in Unreal with the same objects, lights, cameras and sky.

### Hierarchy (Scene mode only)

This decides how your objects arrive in Unreal.

- **As Is**: every object comes in separately. Simple, but a big scene means a long list of loose objects.
- **Grouped**: objects that belong together stay together. Move the group and everything in it moves too.
- **Blueprint**: each group is saved as a reusable Blueprint. If the same group appears many times, it's stored once and reused, which keeps big scenes light.

### Group By

This decides what counts as a group:

- **Parent**: an object and everything parented to it.
- **Collection**: everything inside the same collection.

Objects sitting directly in the Scene Collection aren't grouped; they get their own folder.

Cameras are never put into a group or Blueprint. They always come in as their own camera, so their animation stays exactly as it is.

### Other options

- **Export Folder**: where the exported files are saved on disk.
- **Content Path**: where the files go inside your Unreal project.
- **Name**: the name of this export (and of the level, in Scene mode).
- **Selected Only**: export only what you have selected.
- **Instance Repeated Pieces**: if the same object appears many times inside a group, Unreal draws it as one instanced object. This is faster and uses less memory, so leave it on.
- **Export Custom Normals**: keeps your shading exactly as it looks in Blender. Leave it on unless you want Unreal to calculate the normals itself.
- **Scatter As** (Scene mode only): what scattered objects become in Unreal: *Auto*, *Instanced Actor* or *Foliage* (see Scattered objects below).
- **Characters**: which skinned meshes become characters (see Characters below).
- **Export Actions**: characters also bring every action of their armature as an animation (see Characters below).
- **Control Rig**: *None*, or *FK Control Rig* to get controls for your characters in Unreal (see Characters below).
- **Materials**:
  - **Convert**: each material becomes an instance of the plugin's ready-made master materials. Good for simple setups (image textures into a Principled BSDF).
  - **Rebuild Node Graphs** (default): your node setups are rebuilt as real Unreal material graphs. Materials that use the same setup share one base material (`Materials/Base/M_..._Base`), and each Blender material becomes an instance of it with its own textures and values. 100 materials built from one setup become 1 base material and 100 instances, not 100 materials.
- **Soft Alpha**: what a material becomes in Unreal when its alpha has in-between values, like smoke, a soft fade or tinted glass. **Translucent** (default) is smooth, but Unreal can draw overlapping see-through surfaces in the wrong order. **Dithered Mask** sorts and shadows correctly, but looks a bit grainy. See Transparency below.
- **If a Material Can't Be Done**: what happens to a material that uses something the chosen mode can't do. **Bake** turns it into textures; **Placeholder** gives plain values with the right name, so you can rebuild it in Unreal yourself.

## Rebuild Node Graphs in detail

- **Which values become instance parameters**: every image texture (named after the node's label), every value you named in Blender (a renamed Value or RGB node, or a labelled node group), and any value that differs between materials of the same setup. Everything else stays fixed inside the base material.
- **Node groups** with real logic become shared **Material Functions** (`Materials/Functions/MF_...`). Tiny pass-through groups are opened up in place.
- **Nodes it can rebuild**: Image Texture, UV Map, Texture Coordinate (UV, Generated, Object), Geometry (Position, Normal), Mapping, Math, Vector Math, Mix / MixRGB (all common blend modes), Clamp, Map Range, Color Ramp, Separate / Combine (RGB, XYZ, HSV), Invert, RGB to BW, Gamma, Brightness/Contrast, Hue/Saturation/Value, Normal Map, Bump, Color Attribute, Value, RGB, node groups, Principled BSDF, Diffuse, Emission, Transparent and Mix Shader.
- **Procedural textures**: Noise (every type and dimension), Voronoi (every feature and distance), Wave, Checker, Gradient, Magic, Brick and White Noise. They use Blender's own shader code, so the pattern in Unreal is the same as in Blender, not just similar. White Noise is the one exception: it gives the same kind of random noise, but not the same values.
- **Bump** works like Blender's, including Strength, Distance, Invert and a Normal Map plugged into it.
- **Nodes Unreal can't do live** are handled like this:
  - **Ambient Occlusion**: counts as fully lit; Unreal's own AO does the shading.
  - **Light Path**: uses what the camera sees (so the usual "Is Shadow Ray" glass trick works).
  - Anything else (volumes, Sky Texture, ...) makes that one material fall back to Bake or Placeholder, and the export report says which node it was.
- If you edit a base material in Unreal, a re-import rebuilds it from Blender when its node setup changed. Instances follow the normal Advanced Import choices.

## Transparency

You don't have to change anything in Blender. The exporter looks at the actual alpha values of each material (textures and the nodes after them) and picks the Unreal blend mode:

- **Hard cutout** (only on or off, like leaves, a fence, or a Greater Than node): **Masked**. Thin soft edges still count as a cutout.
- **In-between values** (a gradient, smoke, or Alpha set to 0.5): **Translucent**, or a dithered mask if you set **Soft Alpha** to that. The greys are kept.
- Materials with **Render Method** set to **Blended** in Blender are always Translucent. Use this if a cutout should be see-through at its edges.

The export report lists the materials it found in-between values in. If two materials have the same node setup but one is a cutout and the other is soft, they get two base materials.

## Scattered objects

Rocks, grass, trees or props scattered with **Geometry Nodes** or with **hair / emitter particles** (Render As Object or Collection) stay real copies in Unreal. Each scattered mesh is exported once, and Unreal gets a list of where every copy goes. Nothing is merged into one big mesh, so scenes with many thousands of copies stay light.

**Scatter As** decides what a scatter becomes:

- **Auto** (default): hair particles become Foliage. Geometry Nodes and emitter particles become an Instanced Actor.
- **Instanced Actor**: one actor per scatter (`BP_<name>_Scatter`) with one instanced component per mesh. You can move, hide or delete the whole scatter as one thing. In Blueprint mode, a scatter that belongs to a group is built into that group's Blueprint.
- **Foliage**: each scattered mesh gets a Foliage Type (`Foliage/FT_...`) and the copies are added to the level's foliage. You can erase, select and paint copies in Unreal's Foliage mode. Foliage belongs to the level, so it's never part of a group or Blueprint.

Good to know:

- You get the amount you'd see in a **render**, even if the viewport shows fewer particles.
- If **Show Emitter** is off, the emitter mesh isn't exported.
- Shapes made inside Geometry Nodes (Cube, Ico Sphere, ...) work too.
- **Realize Instances** merges the copies into one mesh inside Blender, so they arrive as one mesh. The export report tells you which objects do this; remove the node to get real copies.
- If the object you scatter on is scaled unevenly, copies can be slanted in a way Unreal can't show. Use **Apply Scale** in Blender first; the report warns you.
- Scatters don't move: they're exported as they are on the current frame.
- **Re-importing foliage**: Quick Import puts Blender's version back, so copies you painted or erased on these Foliage Types are lost. In Advanced Import, pick *Keep Unreal* to keep your edits. Foliage you painted with your own Foliage Types is never touched.

## Characters

A mesh that is skinned to an armature (Armature modifier plus vertex weights) can come into Unreal as a character. The **Characters** setting decides which ones do:

- **Auto** (default): only rigs whose bones actually move in the scene timeline (in Assets mode: rigs that have an action). A still prop rig, like a game-ripped bottle weighted to its one bone, stays a normal static mesh, posed as it looks and grouped with its armature (in Blueprint mode the armature and everything under it, weighted or parented to a bone, is one Blueprint). The export report lists the rigs it kept static.
- **All Skinned Meshes**: every skinned mesh becomes a character.
- **None**: no characters; everything is exported as static meshes.

Armatures used only as parents or sockets (meshes parented to a bone, no weights) are never characters; the bone works like an empty.

- Each armature and the meshes skinned to it become one **Skeletal Mesh** with its **Skeleton**, in `Characters/<name>/`. Only deform bones are exported.
- **Animations** go into `Characters/<name>/Animations/`:
  - `A_<name>_Scene`: what the character does in your scene's timeline (Scene mode).
  - `A_<name>_<action>`: one per action of the armature (if **Export Actions** is on).

  Animation is recorded frame by frame from what Blender really shows, so rigs that use IK, constraints or drivers come out right. Only the bones are exported, not the control rig itself.
- In Scene mode the character is placed where the armature is, already playing its scene animation. It is added to the Level Sequence (`LS_<Name>`) with an animation track. If the armature object itself moves, it gets a transform track too.
- Objects parented to the armature, like a sword on a hand bone, are attached to the character in Unreal at that bone, so they move with it.
- **Control Rig: FK Control Rig** adds two things for each character:
  - `CR_<name>`: a Control Rig with one control per bone, for animating from scratch.
  - In the Level Sequence, the scene animation is put on Unreal's FK Control Rig, so you can edit it with controls right away. The original animation track is kept, just switched off.

## What gets carried over

- Meshes, with their position, rotation and scale
- Materials and textures (color, roughness, metal, normal map, emission, transparency, glass), including packed textures. Formats Unreal can't read reliably (such as .dds game textures) are written as lossless PNG, exactly as Blender shows them.
- Material slots, in the same order as in Blender
- Objects scattered with Geometry Nodes or particles, as real instances or foliage (see Scattered objects above)
- Lights, cameras and the world/HDRI (Scene mode)
- Camera animation: keyframes, animated parents, constraints and tracked cameras (Camera Solver). The camera is recorded on every frame and turned into a Level Sequence (`LS_<Name>`) with the same frame rate and frame range, looking through your active camera.
- Characters: skinned meshes with their skeleton and animations (see Characters above)
- Mirrored objects (negative scale) display correctly

When you export again, Unreal skips anything that hasn't changed, so re-imports are quick.

## Not supported yet

- Shape keys on characters (morph targets): the character comes in with its shape keys as they are set at export
- Animated lights, and animated objects that aren't characters or cameras
- UDIM textures
- Blender's Sky Texture
- Hair strands and fur (Unreal needs a Groom for these)
- Animated scatters and random colors per scattered copy

## Linux + KDE tip

If your desktop freezes while Unreal is open, start Unreal like this:
```bash
SDL_WINDOW_ACTIVATE_WHEN_RAISED=0 UnrealEditor
```

Unreal normally pops up a little notification for every file it imports. On Linux each pop-up is its own window, and a few hundred of them in a minute can crash KDE Plasma's taskbar. So the plugin turns those pop-ups off while it imports and turns them back on when it's done. You still get the progress bar and the summary at the end.

## Making a release

Push a version tag and GitHub builds the zips and publishes the release:
```bash
git tag v0.16.0
git push origin v0.16.0
```
The tag sets the version everywhere, so there's no need to edit version numbers by hand.

To build the same zips on your own machine, run `./build.sh` (they go into `out/`).

## License

GPL-3.0-or-later
