<script setup lang="ts">
/**
 * The reconstructed mesh, rendered with TresJS (Three.js) over a signed URL.
 *
 * Four details are doing real work here:
 *
 * * **The GLB is Draco-compressed.** ODM's `--gltf` export applies
 *   `KHR_draco_mesh_compression`, and `GLTFLoader` rejects such a file outright
 *   unless a `DRACOLoader` is attached. The decoder is served from
 *   `public/draco` (see `scripts/vendor-draco-decoder.mjs`) rather than from a
 *   CDN, so the viewer works on an offline workstation too.
 * * **Z is up.** ODM's georeferenced mesh keeps its own frame: the ground is the
 *   XY plane and Z is altitude. three.js assumes Y is up, so the camera's up
 *   vector is set to Z, the orbit turns around that axis, and the initial fit
 *   uses the same convention. Turning the view therefore never tilts the
 *   building, and the orbit pivots on the centre of the whole model.
 * * **Fit to the model.** ODM output is georeferenced, so the mesh sits far from
 *   the origin and at an arbitrary scale. The camera is positioned from the
 *   model's own bounding box rather than from a fixed position. When a model
 *   has defect patches, the first view frames those patches: a photogrammetry
 *   scene can include distant trees and terrain that would otherwise shrink
 *   the building - and the masks on it - to a few pixels.
 * * **Failure is a state, not a timer.** The loader reports a real load error.
 *   A slow download or a Draco decode is still loading, never a failure, so the
 *   viewer shows its failure state only when the loader says so, and asks the
 *   parent once to refresh the URL, since a signed URL can expire.
 *
 * ## Rendering on demand
 *
 * The canvas draws only when something changed: the camera moved, the canvas
 * was resized, the tab came back to the foreground, or the WebGL context was
 * restored. An idle viewer draws nothing, so a page left open - or in a
 * background tab that is still listed - does not keep the GPU busy and the
 * laptop warm.
 *
 * ## Camera
 *
 * `OrbitControls` around the model's centre: a left drag orbits around the
 * vertical axis, shift (or right) drag pans, the wheel zooms, and touch works
 * the same way. Damping is off, because damping needs frames after the pointer
 * stops and an on-demand canvas has none to spend.
 *
 * ## The mesh and nothing else
 *
 * There is no toolbar over the canvas. Loading and failure are the only two
 * things this component draws on top of the scene.
 *
 * The parent keys this component by model URL, so a different URL mounts a
 * fresh viewer instead of re-pointing a live loader; the URL is read once and
 * never watched.
 */

import { computed, defineComponent, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import type { PropType } from 'vue'
import { useI18n } from 'vue-i18n'

import { TresCanvas, useTres } from '@tresjs/core'
import {
  Box3,
  BufferAttribute,
  BufferGeometry,
  Color,
  DoubleSide,
  Mesh,
  MeshBasicMaterial,
  Raycaster,
  Texture,
  Vector2,
  Vector3,
} from 'three'
import type { Camera } from 'three'
import { OrbitControls } from 'three/examples/jsm/controls/OrbitControls.js'
import { DRACOLoader } from 'three/examples/jsm/loaders/DRACOLoader.js'
import { GLTFLoader } from 'three/examples/jsm/loaders/GLTFLoader.js'
import type { GLTF } from 'three/examples/jsm/loaders/GLTFLoader.js'

import AppIcon from '@/components/AppIcon.vue'
import AppSpinner from '@/components/AppSpinner.vue'
import { defectClassStyle } from '@/utils/defects'
import type { DefectClass, DefectGroup3D } from '@/types/api'

const { t } = useI18n()

const props = defineProps<{
  /** Signed URL of the `.glb`; expires, so it is used now and never stored. */
  url: string
  /** Projected 2D masks, already grouped by physical defect on the server. */
  defectGroups?: DefectGroup3D[]
  /** The patch whose photo is open; it stays solid while the panel shows it. */
  selectedGroupId?: string | null
}>()

const emit = defineEmits<{
  /** The loader could not fetch or parse the model. */
  failed: []
  /** A patch was clicked: the caller opens the photo of that defect. */
  select: [group: DefectGroup3D]
}>()

//: Files vendor'd into the build by `npm run vendor:draco` - DRACOLoader
//: fetches them by URL, so they cannot simply be imported.
const DRACO_DECODER_PATH = '/draco/'

//: ODM's georeferenced frame: Z is the altitude, so Z is what is "up".
const UP: [number, number, number] = [0, 0, 1]

/**
 * The camera: orbit controls, mounted inside `<TresCanvas>` so it can reach the
 * camera and the canvas that TresJS created.
 *
 * `update()` is what applies the orbit, the pan and the dolly, and every
 * applied change dispatches `change`; that event is what asks the on-demand
 * canvas for a frame. `handleResize` is not needed: the controls read the
 * element's size when a drag starts, and the observer below only asks for a
 * frame so the new size is drawn.
 */
const OrbitCamera = defineComponent({
  name: 'OrbitCamera',
  props: {
    /** Where the model is framed from: the parent's fit, in world units. */
    position: { type: Array as unknown as PropType<[number, number, number]>, required: true },
    /** What the camera orbits around and pans relative to: the model's centre. */
    target: { type: Array as unknown as PropType<[number, number, number]>, required: true },
    /** Half the model's largest extent, for the zoom limits below. */
    radius: { type: Number, required: true },
    /** Bumped when a new overlay is built, so the on-demand canvas redraws. */
    revision: { type: Number, required: true },
  },
  setup(props) {
    const { camera, renderer, invalidate } = useTres()
    const element = renderer.domElement

    let controls: OrbitControls | null = null

    const resized = new ResizeObserver(() => invalidate())

    /** Limits relative to the model, so they hold for any projection and scale. */
    function applyLimits(): void {
      if (!controls) return
      controls.minDistance = props.radius * 0.05
      controls.maxDistance = props.radius * 30
    }

    /**
     * Put the camera where the parent's fit wants it, and aim it at the centre.
     *
     * Done in one function at one moment: the controls derive the orbit from
     * the camera's position relative to the target, so the two have to be set
     * together, and `update()` then makes both take effect.
     */
    /** Set once the first view is placed; later views fly there instead of jumping. */
    let placed = false
    let flight = 0

    /**
     * Glide from the current view to the requested one (0.7 s, eased), so a
     * reader picking a defect in the list sees where on the building it is
     * rather than being teleported. Each frame asks the on-demand canvas for a
     * redraw; a newer flight cancels an older one.
     */
    function flyCamera(): void {
      if (!controls) return
      const active = controls
      const token = ++flight
      const fromPosition = active.object.position.clone()
      const fromTarget = active.target.clone()
      const toPosition = new Vector3(...props.position)
      const toTarget = new Vector3(...props.target)
      const started = performance.now()
      const DURATION = 700
      applyLimits()
      const step = (now: number): void => {
        if (token !== flight || controls !== active) return
        const linear = Math.min(1, (now - started) / DURATION)
        const eased = 1 - Math.pow(1 - linear, 3)
        active.object.position.lerpVectors(fromPosition, toPosition, eased)
        active.target.lerpVectors(fromTarget, toTarget, eased)
        active.update()
        invalidate()
        if (linear < 1) window.requestAnimationFrame(step)
      }
      window.requestAnimationFrame(step)
    }

    function placeCamera(): void {
      if (!controls) return
      if (placed) {
        flyCamera()
        return
      }
      placed = true
      controls.object.position.set(props.position[0], props.position[1], props.position[2])
      controls.target.set(props.target[0], props.target[1], props.target[2])
      applyLimits()
      controls.update()
      // `controls.update()` changes the camera's quaternion, but in an
      // on-demand canvas no render has necessarily happened yet. Refresh the
      // world matrix now so the very next frame uses the new view instead of
      // the previous target.
      controls.object.updateMatrixWorld(true)
      invalidate()
    }

    /** A context restored by the browser has lost its GPU resources: draw again. */
    function onContextRestored(): void {
      invalidate()
    }

    /** True between a drag or wheel step's `start` and `end` events. */
    let interacting = false

    /** Applies pending input once per frame while the user is interacting. */
    function pumpOrbit(): void {
      if (!interacting || !controls) return
      controls.update()
      window.requestAnimationFrame(pumpOrbit)
    }

    function startOrbit(): void {
      if (interacting) return
      interacting = true
      pumpOrbit()
    }

    /** Last application of the input: a wheel step is applied only here. */
    function endOrbit(): void {
      interacting = false
      controls?.update()
    }

    /** Coming back to the tab: the canvas may be stale after being hidden. */
    function onVisibilityChange(): void {
      if (document.visibilityState === 'visible') invalidate()
    }

    /**
     * Build the controls as soon as TresJS has a camera to hand them.
     *
     * The perspective camera is declared beside this component and registers
     * itself after the first render, so on the first pass there is nothing to
     * control yet. The up vector has to be set before the controls read it.
     */
    watch(
      () => camera.value,
      (value) => {
        if (!value || controls) return
        value.up.set(UP[0], UP[1], UP[2])
        controls = new OrbitControls(value as Camera, element)

        //: Damping would need frames after the pointer stops; the canvas only
        //: draws on demand, so the orbit simply stops where the pointer does.
        controls.enableDamping = false
        controls.rotateSpeed = 1
        controls.panSpeed = 0.8
        controls.zoomSpeed = 1.2
        //: Every applied change asks for a frame - the only way the canvas
        //: learns that anything moved.
        controls.addEventListener('change', () => invalidate())
        //: OrbitControls only applies a drag or a wheel step inside `update()`, and
        //: the usual render loop that would call it every frame is gone. So the
        //: controls are pumped from `start` until `end`, and idle draws nothing.
        controls.addEventListener('start', startOrbit)
        controls.addEventListener('end', endOrbit)

        placeCamera()
        resized.observe(element)
      },
      { immediate: true },
    )

    watch([() => props.position, () => props.target, () => props.radius], placeCamera)
    watch(() => props.revision, () => invalidate())

    element.addEventListener('webglcontextrestored', onContextRestored)
    document.addEventListener('visibilitychange', onVisibilityChange)

    onBeforeUnmount(() => {
      element.removeEventListener('webglcontextrestored', onContextRestored)
      document.removeEventListener('visibilitychange', onVisibilityChange)
      resized.disconnect()
      interacting = false
      flight += 1
      // Detaches the pointer and wheel listeners the constructor attached, so a
      // viewer that is gone cannot be driven by events meant for the next one.
      controls?.dispose()
      controls = null
    })

    // Nothing to render: this component *is* the control, and the canvas around
    // it is TresJS's own element.
    return () => null
  },
})

/**
 * Pointer picking for the defect patches.
 *
 * The canvas renders on demand, so a hover is not merely a CSS effect: the
 * patch's material becomes solid, which means the scene has to be drawn again -
 * hence the `invalidate()` on every change.
 *
 * A click is a press and a release that did not travel: OrbitControls uses the
 * same pointer for orbiting, and a drag that happens to end over a patch must
 * not open it. The 5 px allowance is the usual click slop.
 */
const OverlayPicker = defineComponent({
  name: 'OverlayPicker',
  props: {
    /** The decal meshes to test against, one per physical defect. */
    overlays: { type: Array as unknown as PropType<Mesh[]>, required: true },
  },
  emits: {
    hover: (_mesh: Mesh | null) => true,
    pick: (_mesh: Mesh) => true,
  },
  setup(props, { emit }) {
    const { camera, renderer, invalidate } = useTres()
    const element = renderer.domElement
    const raycaster = new Raycaster()
    const pointer = new Vector2()
    let pressed: { x: number; y: number } | null = null
    let hovered: Mesh | null = null

    /** The patch under the pointer, or null over bare mesh. */
    function meshAt(event: PointerEvent): Mesh | null {
      const activeCamera = camera.value
      if (!activeCamera || props.overlays.length === 0) return null
      const rect = element.getBoundingClientRect()
      if (rect.width === 0 || rect.height === 0) return null
      pointer.set(
        ((event.clientX - rect.left) / rect.width) * 2 - 1,
        -((event.clientY - rect.top) / rect.height) * 2 + 1,
      )
      raycaster.setFromCamera(pointer, activeCamera as Camera)
      const [hit] = raycaster.intersectObjects(props.overlays, false)
      return (hit?.object as Mesh | undefined) ?? null
    }

    function setHovered(mesh: Mesh | null): void {
      if (mesh === hovered) return
      hovered = mesh
      element.style.cursor = mesh ? 'pointer' : ''
      emit('hover', mesh)
      invalidate()
    }

    function onPointerMove(event: PointerEvent): void {
      // While the pointer is down the user is orbiting: do not highlight
      // whatever happens to pass under the cursor on the way.
      if (pressed) return
      setHovered(meshAt(event))
    }

    function onPointerDown(event: PointerEvent): void {
      pressed = { x: event.clientX, y: event.clientY }
    }

    function onPointerUp(event: PointerEvent): void {
      const start = pressed
      pressed = null
      if (!start) return
      if (Math.hypot(event.clientX - start.x, event.clientY - start.y) > 5) return
      const mesh = meshAt(event)
      if (mesh) emit('pick', mesh)
    }

    function onPointerLeave(): void {
      pressed = null
      setHovered(null)
    }

    onMounted(() => {
      element.addEventListener('pointermove', onPointerMove)
      element.addEventListener('pointerdown', onPointerDown)
      element.addEventListener('pointerup', onPointerUp)
      element.addEventListener('pointerleave', onPointerLeave)
    })

    onBeforeUnmount(() => {
      element.removeEventListener('pointermove', onPointerMove)
      element.removeEventListener('pointerdown', onPointerDown)
      element.removeEventListener('pointerup', onPointerUp)
      element.removeEventListener('pointerleave', onPointerLeave)
      element.style.cursor = ''
    })

    // Nothing to render: like `OrbitCamera`, this component only drives the
    // canvas it lives in.
    return () => null
  },
})

//: A loader this component owns, rather than `useGLTF`: that composable keeps
//: no error the component can see, so a failed fetch could only ever look like
//: a slow one. Here the promise resolves with the scene or rejects with the cause.
//: `shallowRef` on purpose: a deep `ref` would wrap the three.js objects in Vue
//: proxies, and three.js's own read-only matrices then throw on every frame.
const model = shallowRef<GLTF | null>(null)
const loadError = ref<unknown>(null)
//: True while bytes are still arriving; once they are all in, what is left is
//: the decode, which is preparation rather than transfer.
const downloading = ref(true)
let unmounted = false

const draco = new DRACOLoader()
draco.setDecoderPath(DRACO_DECODER_PATH)
const gltfLoader = new GLTFLoader()
gltfLoader.setDRACOLoader(draco)

gltfLoader
  .loadAsync(props.url, (event) => {
    if (event.lengthComputable && event.loaded >= event.total) downloading.value = false
  })
  .then((gltf) => {
    if (!unmounted) model.value = gltf
  })
  .catch((cause: unknown) => {
    if (!unmounted) loadError.value = cause ?? new Error('model failed to load')
  })
  .finally(() => draco.dispose())

/**
 * Release the model's GPU memory when the viewer goes away.
 *
 * three.js never frees geometry, materials or textures on its own: they stay
 * on the GPU (and their arrays in the JS heap) until `dispose()` is called. The
 * viewer used to free only the defect overlays, so every visit to the 3D page
 * left a whole decoded building behind - about 10 MB of heap per visit, and
 * the matching textures on the GPU.
 */
function disposeModel(): void {
  const scene = model.value?.scene
  if (!scene) return
  scene.traverse((object) => {
    const mesh = object as Mesh
    mesh.geometry?.dispose()
    const materials = mesh.material
      ? Array.isArray(mesh.material)
        ? mesh.material
        : [mesh.material]
      : []
    for (const material of materials) {
      for (const value of Object.values(material)) {
        if (value instanceof Texture) value.dispose()
      }
      material.dispose()
    }
  })
  scene.clear()
  model.value = null
}

onBeforeUnmount(() => {
  unmounted = true
  disposeModel()
})

const cameraPosition = ref<[number, number, number]>([3, 2, 5])
const controlsTarget = ref<[number, number, number]>([0, 0, 0])
//: Half the model's largest extent, so the camera limits in `OrbitCamera` can be
//: expressed relative to the building rather than in absolute units.
const modelRadius = ref(1)
const rendererFailed = ref(false)

//: One mesh per physical defect. `shallowRef` keeps three.js objects out of
//: Vue's deep proxy, for the same reason `model` is shallow: proxying a
//: BufferGeometry makes its typed arrays and matrix reads throw.
const overlayMeshes = shallowRef<Mesh[]>([])
//: Incremented whenever overlays are built or restyled. The canvas renders on
//: demand, so a changed scene has to ask it for a frame explicitly.
const overlayRevision = ref(0)
//: See-through at rest, so the facade reads through the mask; solid while the
//: pointer is on it or its photo is open, which is what "this patch" looks
//: like on a textured wall.
const OVERLAY_OPACITY = 0.62
const OVERLAY_ACTIVE_OPACITY = 1
//: The patch under the pointer, as the picker reported it.
const hoveredMesh = shallowRef<Mesh | null>(null)

function disposeOverlays(): void {
  for (const overlay of overlayMeshes.value) {
    overlay.geometry.dispose()
    const material = overlay.material
    if (Array.isArray(material)) material.forEach((item) => item.dispose())
    else material.dispose()
  }
  overlayMeshes.value = []
  hoveredMesh.value = null
}

/**
 * Turn each server group into a translucent triangle patch on the surface.
 *
 * The vertices are in the GLB's own coordinate frame, so no transform is
 * needed. `polygonOffset` pulls the patch towards the camera by a few depth
 * units: without it the overlay and the textured wall fight for the same
 * pixels and flicker while orbiting.
 */
function rebuildOverlays(): void {
  disposeOverlays()
  const groups = props.defectGroups ?? []
  overlayMeshes.value = groups.flatMap((group) => {
    if (group.vertices.length === 0 || group.faces.length === 0) return []
    const geometry = new BufferGeometry()
    geometry.setAttribute(
      'position',
      new BufferAttribute(new Float32Array(group.vertices.flat()), 3),
    )
    geometry.setIndex(group.faces.flat())
    geometry.computeVertexNormals()
    const material = new MeshBasicMaterial({
      color: new Color(defectClassStyle(group.defect_class).stroke),
      transparent: true,
      opacity: OVERLAY_OPACITY,
      side: DoubleSide,
      depthWrite: false,
      depthTest: true,
      polygonOffset: true,
      polygonOffsetFactor: -4,
      polygonOffsetUnits: -4,
      toneMapped: false,
    })
    const mesh = new Mesh(geometry, material)
    mesh.renderOrder = 4
    // The decal is authoritative and small; do not let a bounding sphere that
    // three.js derived from a custom attribute cull it.
    mesh.frustumCulled = false
    mesh.name = `defect-group-${group.id}`
    // The picker only hands back a mesh; the id is how the parent turns that
    // back into the defect it belongs to.
    mesh.userData.groupId = group.id
    return [mesh]
  })
  overlayRevision.value += 1
}

watch(() => props.defectGroups, rebuildOverlays, { immediate: true })
onBeforeUnmount(disposeOverlays)

/** Make the hovered patch - and the open one - solid; the rest stay see-through. */
function paintOverlays(): void {
  const selectedId = props.selectedGroupId ?? null
  for (const mesh of overlayMeshes.value) {
    const active = mesh === hoveredMesh.value || mesh.userData.groupId === selectedId
    const material = mesh.material
    const items = Array.isArray(material) ? material : [material]
    for (const item of items) {
      if (item instanceof MeshBasicMaterial) {
        item.opacity = active ? OVERLAY_ACTIVE_OPACITY : OVERLAY_OPACITY
      }
    }
  }
  overlayRevision.value += 1
}

watch([hoveredMesh, overlayMeshes, () => props.selectedGroupId], paintOverlays)

function onHover(mesh: Mesh | null): void {
  hoveredMesh.value = mesh
}

function onPick(mesh: Mesh): void {
  const group = (props.defectGroups ?? []).find(
    (item) => item.id === mesh.userData.groupId,
  )
  if (group) emit('select', group)
}

//: The loader's own verdict. A model that is merely slow has no error and stays
//: in the loading state.
const loadFailed = computed(() => !model.value && loadError.value !== null)
const failed = computed(() => rendererFailed.value || loadFailed.value)
const loading = computed(() => !model.value && !failed.value)

watch(loadFailed, (value) => {
  if (value) emit('failed')
})

//: Vertical field of view in degrees; reused by the fit maths below.
const FOV = 45


/**
 * Open on the whole building. The view used to open on the box around the
 * defects, which on a real model meant a close-up of the roof with no defect
 * in frame; the list below is how a reader reaches each defect now.
 */
function showAll(): void {
  const scene = model.value?.scene
  if (!scene) return
  const box = new Box3().setFromObject(scene)
  if (box.isEmpty()) return
  frameBox(box, null)
}

/** Point the camera at a box, from `direction` (or the default oblique angle). */
function frameBox(box: Box3, direction: Vector3 | null): void {
  const size = box.getSize(new Vector3())
  const centre = box.getCenter(new Vector3())
  const radius = Math.max(size.x, size.y, size.z) / 2 || 1
  const distance = (radius / Math.tan((FOV * Math.PI) / 360)) * 1.4
  const view = (direction ?? new Vector3(0.55, 0.75, 0.4)).clone().normalize()
  cameraPosition.value = [
    centre.x + distance * view.x,
    centre.y + distance * view.y,
    centre.z + distance * view.z,
  ]
  controlsTarget.value = [centre.x, centre.y, centre.z]
  modelRadius.value = Math.max(modelRadius.value, radius)
}

/**
 * Fly to one defect, from the side it can be seen from.
 *
 * The camera goes out along the patch's surface normal (the area-weighted
 * mean of its triangles' normals), turned to face away from the building's
 * centre so it never ends up inside a wall; a patch too thin to have a stable
 * normal falls back to the direction from the model's centre to the patch. The
 * distance frames the patch with room around it, and never closer than a few
 * metres, so a 10 cm crack is shown in its context.
 */
function focusGroup(group: DefectGroup3D): void {
  if (group.vertices.length === 0) return
  const box = new Box3()
  for (const vertex of group.vertices) box.expandByPoint(new Vector3(vertex[0], vertex[1], vertex[2]))
  const centre = box.getCenter(new Vector3())

  const normal = new Vector3()
  const a = new Vector3()
  const b = new Vector3()
  const c = new Vector3()
  for (const [i, j, k] of group.faces) {
    const p = group.vertices[i]
    const q = group.vertices[j]
    const r = group.vertices[k]
    if (!p || !q || !r) continue
    a.set(p[0], p[1], p[2])
    b.set(q[0], q[1], q[2])
    c.set(r[0], r[1], r[2])
    // Cross product length is twice the triangle's area: an area-weighted sum.
    normal.add(b.sub(a).cross(c.sub(a)))
  }
  const modelCentre = model.value?.scene
    ? new Box3().setFromObject(model.value.scene).getCenter(new Vector3())
    : centre.clone()
  const outward = centre.clone().sub(modelCentre)
  let direction = normal.lengthSq() > 1e-12 ? normal.normalize() : outward.clone().normalize()
  if (outward.lengthSq() > 1e-12 && direction.dot(outward) < 0) direction = direction.negate()
  if (direction.lengthSq() < 1e-12) direction = new Vector3(0.55, 0.75, 0.4).normalize()

  const size = box.getSize(new Vector3())
  const extent = Math.max(size.x, size.y, size.z, 0.5)
  const distance = Math.max(4, (extent * 2.5) / Math.tan((FOV * Math.PI) / 360))
  cameraPosition.value = [
    centre.x + direction.x * distance,
    centre.y + direction.y * distance,
    centre.z + direction.z * distance,
  ]
  controlsTarget.value = [centre.x, centre.y, centre.z]
}

watch(model, (loaded) => {
  if (loaded) showAll()
})

defineExpose({ focusGroup, showAll })

// ------------------------------------------------------------ defect list
const LIST_STORAGE_KEY = 'facade.ui.model3d.defectsOpen'

function readListOpen(): boolean {
  try {
    return window.localStorage.getItem(LIST_STORAGE_KEY) !== 'false'
  } catch {
    return true
  }
}

/** Whether the defect list is unfolded; remembered between visits. */
const listOpen = ref(readListOpen())

watch(listOpen, (open) => {
  try {
    window.localStorage.setItem(LIST_STORAGE_KEY, String(open))
  } catch {
    // Storage blocked (private mode): the list simply starts unfolded.
  }
})

function pickFromList(group: DefectGroup3D): void {
  focusGroup(group)
  emit('select', group)
}
</script>

<template>
  <div class="relative h-full w-full overflow-hidden bg-slate-950">
    <TresCanvas
      class="h-full w-full"
      clear-color="#0a1018"
      render-mode="on-demand"
      :antialias="true"
      :window-size="false"
      @error="rendererFailed = true"
    >
      <TresPerspectiveCamera :position="cameraPosition" :fov="FOV" :near="0.01" :far="500000" />
      <OrbitCamera
        :position="cameraPosition"
        :target="controlsTarget"
        :radius="modelRadius"
        :revision="overlayRevision"
      />

      <!--
        Ambient fill plus two opposing directional lights: a single light would
        leave the facade's far side black, and a photogrammetry mesh is often
        lit from one direction in its own texture.
      -->
      <TresAmbientLight :intensity="1.6" />
      <TresDirectionalLight :position="[3, 4, 5]" :intensity="2.2" />
      <TresDirectionalLight :position="[-4, -3, -3]" :intensity="0.9" />

      <OverlayPicker :overlays="overlayMeshes" @hover="onHover" @pick="onPick" />

      <primitive v-if="model?.scene" :object="model.scene" />
      <primitive
        v-for="overlay in overlayMeshes"
        :key="overlay.uuid"
        :object="overlay"
      />
    </TresCanvas>

    <!-- Loading -->
    <div
      v-if="loading"
      class="absolute inset-0 flex flex-col items-center justify-center gap-3 bg-slate-950/90 text-slate-300"
    >
      <AppSpinner label="" class="scale-125" />
      <p class="text-sm">
        {{
          downloading
            ? t('inspector.model3d.viewer.downloading')
            : t('inspector.model3d.viewer.preparing')
        }}
      </p>
    </div>

    <!-- Failure: the 2D inspector still has everything. -->
    <div
      v-else-if="failed"
      class="absolute inset-0 flex flex-col items-center justify-center gap-2 px-8 text-center"
    >
      <AppIcon name="alert" class="h-6 w-6 text-amber-400" />
      <p class="text-sm font-medium text-slate-200">
        {{ t('inspector.model3d.viewer.failedTitle') }}
      </p>
      <p class="max-w-sm text-xs text-slate-400">
        {{ t('inspector.model3d.viewer.failedBody') }}
      </p>
    </div>

    <!--
      The one column over the model, on the left: the page's status card (slot
      `status`), the defect list (foldable, remembered) and the open defect's
      photo and note (slot `details`). The list already pairs each colour with
      its class, so there is no separate colour key. Same width and spacing for
      every card; the column scrolls as a whole instead of cards overlapping,
      and on a narrow screen it stops at about half the height so part of the
      model always stays visible and draggable. The right side is left free for
      orbiting the camera.
    -->
    <div
      class="absolute top-4 left-4 z-10 flex max-h-[55%] w-80 max-w-[calc(100%-2rem)] flex-col gap-2 overflow-y-auto overscroll-contain sm:max-h-[calc(100%-2rem)]"
    >
      <slot name="status" />

      <section
        v-if="!loading && !failed"
        class="flex shrink-0 flex-col overflow-hidden rounded-xl border border-white/10 bg-slate-950/80 text-slate-200 shadow-lg backdrop-blur-sm"
      >
        <button
          type="button"
          class="flex w-full items-center justify-between gap-2 px-3.5 py-2.5 text-left focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-blue-400"
          :aria-expanded="listOpen"
          :aria-label="listOpen ? t('inspector.model3d.list.hide') : t('inspector.model3d.list.show')"
          @click="listOpen = !listOpen"
        >
          <span class="text-[11px] font-semibold tracking-wide text-slate-300 uppercase">
            {{ t('inspector.model3d.list.title') }}
            <span class="ml-1 rounded-full bg-white/10 px-1.5 py-0.5 text-[10px] tabular-nums">{{ (defectGroups ?? []).length }}</span>
          </span>
          <AppIcon :name="listOpen ? 'close' : 'menu'" class="h-3.5 w-3.5 text-slate-400" />
        </button>
        <div v-if="listOpen" class="border-t border-white/10 px-2 py-2">
          <p v-if="(defectGroups ?? []).length === 0" class="px-1.5 py-1 text-xs text-slate-400">
            {{ t('inspector.model3d.list.empty') }}
          </p>
          <ul v-else class="space-y-1">
            <li v-for="group in defectGroups" :key="group.id">
              <button
                type="button"
                class="flex w-full items-start gap-2 rounded-lg px-1.5 py-1.5 text-left transition hover:bg-white/10 focus-visible:outline-2 focus-visible:outline-blue-400"
                :class="group.id === selectedGroupId ? 'bg-white/15 ring-1 ring-white/25' : ''"
                :aria-pressed="group.id === selectedGroupId"
                :aria-label="t('inspector.model3d.list.focus', { label: t(defectClassStyle(group.defect_class).labelKey).toLowerCase() })"
                @click="pickFromList(group)"
              >
                <span
                  class="mt-1 h-2.5 w-2.5 shrink-0 rounded-full ring-2 ring-white/20"
                  :style="{ backgroundColor: defectClassStyle(group.defect_class).stroke }"
                />
                <span class="min-w-0 flex-1">
                  <span class="flex items-center justify-between gap-2 text-xs">
                    <span class="font-medium text-slate-100">{{ t(defectClassStyle(group.defect_class).labelKey) }}</span>
                    <span class="shrink-0 text-[11px] text-slate-400">{{ t('inspector.counts.photos', group.source_count) }}</span>
                  </span>
                  <span v-if="group.comment" class="mt-0.5 block truncate text-[11px] text-slate-400" :title="group.comment">
                    {{ group.comment }}
                  </span>
                </span>
              </button>
            </li>
          </ul>
        </div>
        <div v-if="listOpen" class="border-t border-white/10 px-2 py-2">
          <button
            type="button"
            class="inline-flex w-full items-center justify-center gap-1.5 rounded-lg border border-white/15 px-2.5 py-1.5 text-xs font-medium text-slate-200 transition hover:bg-white/10 focus-visible:outline-2 focus-visible:outline-blue-400"
            @click="showAll"
          >
            <AppIcon name="expand" class="h-3.5 w-3.5" />
            {{ t('inspector.model3d.list.showAll') }}
          </button>
        </div>
      </section>

      <slot name="details" />
    </div>

  </div>
</template>
