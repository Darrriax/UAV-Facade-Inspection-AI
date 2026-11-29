<script setup lang="ts">
/**
 * Where on the building: the reconstructed mesh, seen from outside, with a point
 * on the damage.
 *
 * **A still, not a second viewer.** The report prints one card per defect; a
 * live orbit camera per card would mean one WebGL context per damage, and a
 * browser only allows a handful. This renders the scene once into an offscreen
 * canvas, keeps the picture, and releases the context - so a report with forty
 * defects shows forty pictures and holds none of the GPU. The picture is also
 * handed to the page (`ready`), which sends it with the PDF download: the
 * document then prints exactly this view.
 *
 * **The mesh is downloaded once per model, not per visit.** The parsed scene is
 * cached by the model's id at module level - not by its URL, which is re-signed
 * on every request and would make each visit a new download - and cloned per
 * snapshot (geometries are shared, so a clone costs almost nothing). Finished
 * stills are cached too, so reopening the report draws nothing at all; the page
 * calls `releaseLocationModels()` when it is left, which frees the mesh while
 * the small stills stay.
 *
 * **The camera faces the damage.** It sits along the patch's normal - turned
 * away from the building's centre, the side the damage faces - and looks at the
 * defect, at a third of the distance a whole-building shot needs. Z is up
 * (ODM's georeferenced frame uses Z for altitude) unless the camera looks
 * straight down at a roof, where Z up is undefined. The marker is drawn over the
 * mesh, so a stray triangle in front of it cannot hide it.
 *
 * **Failure is quiet.** A mesh that will not load leaves the photo and the note
 * as the record; the report itself never fails because a picture could not be
 * drawn.
 */

import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'

import {
  AmbientLight,
  Box3,
  Color,
  DirectionalLight,
  Mesh,
  MeshBasicMaterial,
  PerspectiveCamera,
  Scene,
  SphereGeometry,
  Vector3,
  WebGLRenderer,
} from 'three'
import type { GLTF } from 'three/examples/jsm/loaders/GLTFLoader.js'

import AppSpinner from '@/components/AppSpinner.vue'
import type { DefectClass } from '@/types/api'
import { defectClassStyle } from '@/utils/defects'
import { loadLocationModel, locationSnapshots } from '@/utils/locationModels'

const props = defineProps<{
  /** Signed URL of the project's `.glb`; expires, so it is used and not stored. */
  url: string
  /** The model's id: what the mesh and the stills are cached by. */
  modelId: string
  /** Unit normal of the patch (any sign), or null to look from the model's centre. */
  normal: [number, number, number] | null
  /** The patch centre, in the mesh's own coordinate frame. */
  x: number
  y: number
  z: number
  defectClass: DefectClass
}>()

const emit = defineEmits<{
  /** The still is drawn (a JPEG data URI): what the PDF prints for this defect. */
  ready: [image: string]
}>()

const { t } = useI18n()

//: 800x600: sharp enough for a ~90 mm wide print, and the size the PDF gets.
const WIDTH = 800
const HEIGHT = 600

/** Distance at which the whole building fits the frame, in model radii. */
const FULL_SHOT_DISTANCE = 2.6

/**
 * Camera distance from the aim point, as a multiple of the model's radius.
 *
 * This view answers "where on the facade", not "what does the building look
 * like", so it sits three times closer than a full-building shot - about half
 * the radius out, a few metres of wall around the damage.
 */
const CAMERA_DISTANCE = FULL_SHOT_DISTANCE / 3

/**
 * Marker radius, in model radii, scaled with the camera so the point keeps the
 * same apparent size it was tuned to: a dot on the wall, not a ball on the roof.
 */
const MARKER_RADIUS = 0.03 * (CAMERA_DISTANCE / FULL_SHOT_DISTANCE)

function snapshotKey(): string {
  return [props.modelId, props.x, props.y, props.z, props.normal?.join(',') ?? '', props.defectClass].join('|')
}

/**
 * Render one still of the model with the marker, and release the GPU context.
 *
 * `preserveDrawingBuffer` is what allows the PNG to be read back after the
 * draw; without it the canvas is cleared once the frame is composited.
 */
function draw(gltf: GLTF): string | null {
  const canvas = document.createElement('canvas')
  canvas.width = WIDTH
  canvas.height = HEIGHT

  const renderer = new WebGLRenderer({
    canvas,
    antialias: true,
    preserveDrawingBuffer: true,
  })
  renderer.setPixelRatio(1)
  // Explicit, not implied by the canvas: three's default drawing size is
  // 300x150, and without this the scene would render into a corner of the image.
  renderer.setSize(WIDTH, HEIGHT, false)
  renderer.setClearColor(0x0a1018, 1)

  const scene = new Scene()
  // A clone shares the loaded geometries and materials, so no per-card parse.
  const model = gltf.scene.clone(true)
  model.updateMatrixWorld(true)
  scene.add(model)

  const bounds = new Box3().setFromObject(model)
  const center = bounds.getCenter(new Vector3())
  const size = bounds.getSize(new Vector3())
  const radius = Math.max(size.length() / 2, 1e-3)

  const defect = new Vector3(props.x, props.y, props.z)
  // The side the damage faces: the patch normal, turned away from the building's
  // centre (a normal's sign depends only on how the faces were wound). Without a
  // normal, the direction from the centre to the defect.
  const outward = defect.clone().sub(center)
  const direction = props.normal
    ? new Vector3(props.normal[0], props.normal[1], props.normal[2])
    : outward.clone()
  if (props.normal && outward.lengthSq() > 1e-12 && direction.dot(outward) < 0) direction.negate()
  if (direction.lengthSq() < 1e-12) {
    // A centre exactly on the model's centre has no side to look from.
    direction.set(0.55, 0.75, 0.4)
  }
  direction.normalize()

  const aim = defect.clone()
  const camera = new PerspectiveCamera(45, WIDTH / HEIGHT, radius / 500, radius * 400)
  // Z up, except when looking (almost) straight down at a roof: Z up is then
  // parallel to the view and the camera's roll would be undefined.
  if (Math.abs(direction.z) > 0.95) camera.up.set(0, 1, 0)
  else camera.up.set(0, 0, 1)
  camera.position.copy(aim).addScaledVector(direction, radius * CAMERA_DISTANCE)
  camera.lookAt(aim)

  scene.add(new AmbientLight(0xffffff, 1.8))
  const key = new DirectionalLight(0xffffff, 2.2)
  key.position.copy(camera.position).sub(aim).normalize().multiplyScalar(radius * 10)
  scene.add(key)
  const fill = new DirectionalLight(0xffffff, 1)
  fill.position.copy(key.position).negate()
  scene.add(fill)

  const colour = new Color(defectClassStyle(props.defectClass).stroke)
  const markerRadius = Math.max(radius * MARKER_RADIUS, 1e-4)
  // Drawn over the mesh (no depth test, last): a stray triangle of the
  // reconstruction in front of the damage must not hide the point.
  const marker = new Mesh(
    new SphereGeometry(markerRadius, 20, 16),
    new MeshBasicMaterial({ color: colour, depthTest: false }),
  )
  marker.renderOrder = 2
  // Lifted just off the surface so it reads as a point on the wall rather than
  // as something buried inside the mesh.
  marker.position.copy(defect).addScaledVector(direction, markerRadius * 0.7)
  scene.add(marker)

  const halo = new Mesh(
    new SphereGeometry(markerRadius * 2.1, 20, 16),
    new MeshBasicMaterial({ color: colour, transparent: true, opacity: 0.22, depthTest: false }),
  )
  halo.renderOrder = 1
  halo.position.copy(marker.position)
  scene.add(halo)

  renderer.render(scene, camera)
  // JPEG: a tenth of a PNG's size, which is what the PDF download carries.
  const image = canvas.toDataURL('image/jpeg', 0.86)

  for (const item of [marker, halo]) {
    item.geometry.dispose()
    const material = item.material
    if (Array.isArray(material)) material.forEach((entry) => entry.dispose())
    else material.dispose()
  }
  renderer.dispose()
  renderer.forceContextLoss()

  return image
}

const snapshot = ref<string | null>(null)
const loading = ref(true)
const failed = ref(false)
let unmounted = false
/** Guards against a slow render for props the component no longer has. */
let generation = 0

async function build(): Promise<void> {
  const key = snapshotKey()
  const cached = locationSnapshots.get(key)
  if (cached !== undefined) {
    snapshot.value = cached
    loading.value = false
    failed.value = false
    emit('ready', cached)
    return
  }

  const current = ++generation
  loading.value = true
  failed.value = false
  try {
    const gltf = await loadLocationModel(props.modelId, props.url)
    if (unmounted || current !== generation) return
    const image = draw(gltf)
    if (image === null) {
      failed.value = true
      return
    }
    locationSnapshots.set(key, image)
    snapshot.value = image
    emit('ready', image)
  } catch {
    if (!unmounted && current === generation) failed.value = true
  } finally {
    if (!unmounted && current === generation) loading.value = false
  }
}

onMounted(build)

watch(() => snapshotKey(), () => {
  snapshot.value = null
  void build()
})

onBeforeUnmount(() => {
  unmounted = true
})

const caption = computed(() => t('inspector.report.entry.location'))
</script>

<template>
  <div
    class="relative aspect-[4/3] w-full overflow-hidden rounded-lg bg-slate-950 ring-1 ring-slate-800"
    :aria-label="caption"
  >
    <img
      v-if="snapshot"
      :src="snapshot"
      :alt="caption"
      class="h-full w-full object-cover"
    />

    <div
      v-else-if="loading"
      class="absolute inset-0 flex items-center justify-center"
    >
      <AppSpinner :label="t('inspector.report.entry.loadingModel')" />
    </div>

    <p
      v-else
      class="absolute inset-0 flex items-center justify-center px-3 text-center text-[11px] text-slate-400"
    >
      {{ t('inspector.report.entry.noModel') }}
    </p>
  </div>
</template>
